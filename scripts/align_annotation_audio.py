"""Offline Qwen worker; never interpolate missing character times."""
from __future__ import annotations
import argparse
import json
import math
from pathlib import Path


def map_tokens(text, mapping, items, repaired, duration):
    """Map the complete sequence in order, quarantining repaired ranges."""
    spoken = [(i, char) for i, char in enumerate(text) if not char.isspace()]
    if len(mapping) != len(text) or ''.join(item['text'] for item in items).lower() != ''.join(c for _, c in spoken).lower():
        raise ValueError('对齐文字与讲稿不一致，请人工校准')
    cursor, tokens, failed = 0, [], set()
    for number, item in enumerate(items):
        positions = [i for i, _ in spoken[cursor:cursor + len(item['text'])]]
        cursor += len(item['text'])
        origins = [mapping[i] for i in positions]
        valid_origins = [origin for origin in origins if origin and origin.get('range')]
        start, end = item['start'], item['end']
        usable = (len(valid_origins) == len(origins) and bool(origins)
                  and all(math.isfinite(v) for v in (start, end))
                  and 0 <= start < end <= duration + .04
                  and number * 2 not in repaired and number * 2 + 1 not in repaired
                  and len({origin['beat_id'] for origin in valid_origins}) == 1)
        if not usable:
            failed.update((origin['beat_id'], tuple(origin['range'])) for origin in valid_origins)
            continue
        bounds = [min(origin['range'][0] for origin in origins), max(origin['range'][1] for origin in origins)]
        tokens.append({'beat_id': origins[0]['beat_id'], 'range': bounds,
                       'text': item['text'], 'start': start, 'end': end,
                       'source': 'qwen_alignment', 'precision': 'character' if len(item['text']) == 1 else 'word'})
    return [token for token in tokens if not any(
        beat == token['beat_id'] and bounds[0] < token['range'][1] and bounds[1] > token['range'][0]
        for beat, bounds in failed)]


def _write_json_atomic(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    tmp.replace(path)


def _detect_alignment_language(text: str) -> str:
    """Detect whether the transcript is predominantly English or Chinese."""
    latin = sum(1 for ch in text if "a" <= ch.lower() <= "z")
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    if latin > 0 and latin >= max(6, cjk * 3):
        return "English"
    return "Chinese"


def _align_one(model, normalize_audios, item: dict, model_name: str, model_revision: str) -> dict:
    audio = normalize_audios(item['audio'])[0]
    language = _detect_alignment_language(str(item.get('text') or ''))
    result = model.align(audio=(audio, 16000), text=item['text'], language=language)[0]
    items = [{'text': entry.text, 'start': entry.start_time, 'end': entry.end_time} for entry in result.items]
    tokens = map_tokens(item['text'], item['mapping'], items, model.aligner_processor.repaired, len(audio) / 16000)
    if not tokens:
        raise ValueError('未测得有效时间，请人工试听校准')
    return {
        'schema_version': 1,
        'time_reference': 'audio',
        'tokens': tokens,
        'cache_key': item['cache_key'],
        'audio_hash': item['cache_key']['audio_hash'],
        'narration_hash': item['cache_key']['narration_hash'],
        'engine': {
            'engine_version': item['cache_key']['engine_version'],
            'model': model_name,
            'model_revision': model_revision,
        },
        'diagnostics': {
            'raw_timestamp_ms': model.aligner_processor.raw,
            'repaired_indices': model.aligner_processor.repaired,
        },
    }


def _load_model(model_name: str, model_revision: str, models_dir: str):
    import torch
    from huggingface_hub import snapshot_download
    from qwen_asr import Qwen3ForcedAligner
    from qwen_asr.inference.qwen3_forced_aligner import Qwen3ForceAlignProcessor
    from qwen_asr.inference.utils import normalize_audios

    class AuditedProcessor(Qwen3ForceAlignProcessor):
        def parse_timestamp(self, words, timestamps):
            self.raw = timestamps.tolist()
            result = super().parse_timestamp(words, timestamps)
            fixed = [v for item in result for v in (item['start_time'], item['end_time'])]
            self.repaired = [i for i, (raw, final) in enumerate(zip(self.raw, fixed)) if raw != final]
            return result

    torch.set_num_threads(2)
    torch.set_num_interop_threads(1)
    model_path = snapshot_download(model_name, revision=model_revision,
                                   cache_dir=models_dir, local_files_only=True)
    model = Qwen3ForcedAligner.from_pretrained(model_path, dtype=torch.bfloat16,
        device_map='cpu', local_files_only=True, low_cpu_mem_usage=True, attn_implementation='sdpa')
    model.aligner_processor = AuditedProcessor()
    return model, normalize_audios


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--input', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--batch-input', type=Path)
    parser.add_argument('--batch-output-dir', type=Path)
    parser.add_argument('--cancel-file', type=Path)
    args = parser.parse_args()

    if args.batch_input:
        if not args.batch_output_dir:
            raise SystemExit('--batch-output-dir is required with --batch-input')
        data = json.loads(args.batch_input.read_text(encoding='utf-8'))
        args.batch_output_dir.mkdir(parents=True, exist_ok=True)
        model, normalize_audios = _load_model(data['model'], data['model_revision'], data['models_dir'])
        for entry in data.get('items') or []:
            if args.cancel_file and args.cancel_file.exists():
                break
            idx = int(entry['index'])
            out_path = args.batch_output_dir / f'{idx}.json'
            try:
                payload = _align_one(model, normalize_audios, entry, data['model'], data['model_revision'])
                _write_json_atomic(out_path, payload)
                print(json.dumps({'index': idx, 'slide_id': entry.get('slide_id'), 'ok': True}, ensure_ascii=False), flush=True)
            except Exception as exc:
                _write_json_atomic(out_path, {'error': str(exc)})
                print(json.dumps({'index': idx, 'slide_id': entry.get('slide_id'), 'ok': False}, ensure_ascii=False), flush=True)
        return

    if not args.input or not args.output:
        raise SystemExit('--input and --output are required')
    data = json.loads(args.input.read_text(encoding='utf-8'))
    model, normalize_audios = _load_model(data['model'], data['model_revision'], data['models_dir'])
    payload = _align_one(model, normalize_audios, data, data['model'], data['model_revision'])
    args.output.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')


if __name__ == '__main__':
    main()
