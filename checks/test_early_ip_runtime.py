from io import BytesIO
from types import SimpleNamespace as NS

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
import pytest

import creation_config_service as config
import image_style_anchor
import image_workflow_service as images
import ip_character_service as ip
from ip_character_routes import router
from database import get_db
from pipeline_lifecycle import write_json_atomic


def as_png(color):
    blob = BytesIO()
    Image.new("RGB", (2, 2), color).save(blob, format="PNG")
    return blob.getvalue()


def test_failed_ip_upload_never_removes_prior_image(tmp_path, monkeypatch):
    project = NS(run_dir=str(tmp_path))
    monkeypatch.setattr(ip, "_project_or_404", lambda *_: project)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: None
    client = TestClient(app)
    endpoint = "/api/projects/test/ip-characters"
    data = {"data": '{"id":"actor","name":"actor"}'}
    red = as_png("red")
    created = client.post(endpoint, data=data, files={"file":("actor.png", red, "image/png")})
    assert created.status_code == 200
    current = created.json()["data"]["characters"][0]
    old = ip.get_character_image_path("test", "actor", None)
    for content, expected in ((b"not an image", 422),(b"x"*120, 413)):
        monkeypatch.setattr(ip, "MAX_IMAGE_UPLOAD_BYTES", 100)
        result = client.post(endpoint, data=data, files={"file":("bad.png", content, "image/png")})
        assert result.status_code == expected, result.text
        assert old.read_bytes() == red
        assert client.get(endpoint).json()["data"]["characters"][0]["image_filename"] == current["image_filename"]
    monkeypatch.setattr(ip,"_save_manifest",lambda *_: (_ for _ in ()).throw(OSError("write failed")))
    with pytest.raises(OSError):
        ip.upsert_ip_character("test", {"id":"actor"}, NS(file=BytesIO(as_png("blue")),filename="image.png"), None)
    assert old.read_bytes() == red
    assert list(old.parent.iterdir()) == [old]


def test_creation_style_anchor_off_roundtrips_without_default_regression(monkeypatch):
    image_style = config._validate_image_style({"template_id":"base","auto_style_anchor":False})
    assert image_style["auto_style_anchor"] is False
    assert "auto_style_anchor" not in config._validate_image_style({"template_id":"base"})
    monkeypatch.setenv("PPT_STUDIO_STEP3_AUTO_STYLE_ANCHOR","1")
    monkeypatch.setattr(image_style_anchor,"get_config_value",lambda p,k,d: image_style.get(k.split(".")[-1],d))
    assert not image_style_anchor.auto_style_anchor_enabled(NS())
    with pytest.raises(config.CreationConfigValidationError):
        config._validate_image_style({"template_id":"base","auto_style_anchor":"false"})


def test_scoped_ip_prompt_goes_only_to_the_requested_slide_and_replaces_stale_section(tmp_path, monkeypatch):
    project = NS(id="test", run_dir=str(tmp_path), name="Project")
    monkeypatch.setattr(ip, "get_project_canvas", lambda p:{"height":1080})
    monkeypatch.setattr(ip, "project_subtitles_enabled", lambda p:False)
    config = ip._empty_manifest()
    config.update(enabled=True, page_scope="selected", selected_slide_ids=["slide_001"],
                  characters=[{"id":"actor","name":"LatestActor"}])
    ip._save_manifest(project, config)
    assert ip.render_ip_character_prompt(project, None) == ""
    assert ip.render_ip_character_prompt(project, "slide_002") == ""
    assert "LatestActor" in ip.render_ip_character_prompt(project,"slide_001")
    previous = "Original user prompt\n<IPCharacterRequirements>OldActor</IPCharacterRequirements>\nPersonal edits"
    revised = ip.refresh_managed_ip_prompt(project,"slide_001",previous,include_references=False)
    assert "OldActor" not in revised and "LatestActor" in revised
    assert "不依赖参考图" in revised and "参考我上传的人物 IP 图" not in revised
    assert "Personal edits" in revised
    assert "IPCharacterRequirements" not in ip.refresh_managed_ip_prompt(project,"slide_002",previous)

    write_json_atomic(tmp_path/"planning/visual_contract.json",{"slides":[
        {"slide_id":"slide_001","main_title":"One"},{"slide_id":"slide_002","main_title":"Two"}]})
    for name, mock in {
        "project_or_404":lambda *_:project, "profile_style_prompt":lambda *_:"style",
        "read_step3_image_system_content":lambda *_:"system", "_image_reference_policy":lambda *_:{"policy":"text_only"},
        "project_generate_prompt_for_slide":lambda p,s,t,ip_prompt_segment,system_content:ip_prompt_segment,
        "build_step3_slide_specific_prompt":lambda slide,*_,**__:slide["main_title"],
        "build_step3_global_image_prompt":lambda *_:"global",
        "enforce_white_generation_background":lambda prompt,*_,**__:prompt,
        "get_project_canvas":lambda *_:{"width":1920,"height":1080,"aspect_ratio":"16:9"},
        "slide_shows_title":lambda *_:True,
        "slide_layout_mode":lambda *_,**__:"classic_ppt",
        "project_layout_mode":lambda *_:"classic_ppt",
    }.items():
        monkeypatch.setattr(images,name,mock)
    response = images.get_slide_prompts("test",None)
    assert response["prompts"][0]["ip_prompt_segment"] and not response["prompts"][1]["ip_prompt_segment"]
    batch = response["batch_prompt"].split("--- Slide slide_001 ---",1)
    assert "LatestActor" not in batch[0]
    first,second = batch[1].split("--- Slide slide_002 ---",1)
    assert "LatestActor" in first and "LatestActor" not in second
