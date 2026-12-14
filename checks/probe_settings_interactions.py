"""Regression probe for the home settings dialogs, against a disposable local server.

PPT_UI_URL must point to the isolated server; set PPT_UI_ISOLATED=1 to authorize
creation of synthetic packages and styles in its disposable account. No provider
requests, credential writes, or changes to pre-existing packages are permitted.
Requires Python Playwright. PPT_UI_CHROME and PPT_UI_EVIDENCE are optional.
"""

import json
import os
import struct
import uuid
import zlib
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright


def sample_png(index):
    """Small RGB swatches; no file picker paths or external media."""

    def chunk(name, raw):
        return (
            struct.pack(">I", len(raw))
            + name
            + raw
            + struct.pack(">I", zlib.crc32(name + raw))
        )

    header = struct.pack(">IIBBBBB", 128, 72, 8, 2, 0, 0, 0)
    pixels = (b"\0" + bytes((32 * index, 82, 177)) * 128) * 72
    body = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
    body += chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b"")
    return {"name": f"swatch-{index}.png", "mimeType": "image/png", "buffer": body}


def examine(browser, url, output, width, height):
    context = browser.new_context(viewport={"width": width, "height": height})
    page = context.new_page()
    page.set_default_timeout(8500)
    loc = page.locator
    label = f"离线设置回归 {width}-{uuid.uuid4().hex[:7]}"
    checks = []
    errors = []
    writes = []
    blocked = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def protect(route):
        request = route.request
        path = urlparse(request.url).path
        if not request.url.startswith(url + "/"):
            route.abort()
            return
        if request.method == "GET":
            route.continue_()
            return
        if (
            request.method == "POST"
            and path == "/api/image-style/project-templates/with-references"
        ):
            writes.append(path)
            route.continue_()
            return
        if (
            request.method == "POST"
            and path == "/api/creation-configs"
            and request.post_data_json["name"] == label
        ):
            writes.append(path)
            route.continue_()
            return
        blocked.append(path)
        route.fulfill(status=403, json={"detail": "隔离探针禁止的请求"})

    context.route("**/*", protect)

    def passed(key):
        assert not errors and not blocked, (errors, blocked)
        page.screenshot(path=output / f"{width}-{key}.png", animations="disabled")
        checks.append(key)
        print(width, key, "OK", flush=True)

    def open_protocol():
        trigger = loc(
            '[data-select-menu-for="model-form-protocol"] .ppt-select-menu-trigger'
        )
        trigger.click()
        menu = loc("#" + trigger.get_attribute("aria-controls"))
        expect(menu).to_be_visible()
        return menu

    try:
        page.goto(url, wait_until="domcontentloaded")
        loc("#btn-open-model-management").click()
        model = loc("#modal-model-management")
        expect(model).to_be_visible()
        expect(loc("#btn-cancel-model-edit")).to_be_hidden()
        passed("AS-CAN")

        loc("#btn-save-model").click()
        expect(loc("#model-form-name")).to_be_focused()
        expect(loc("#model-form-name")).to_have_attribute("aria-invalid", "true")
        loc("[data-model-kind=text]").press("ArrowRight")
        expect(loc("[data-model-kind=image]")).to_be_focused()
        expect(model.locator(".field-error")).to_have_count(0)
        page.keyboard.press("End")
        expect(loc("#model-form-tts-provider-row")).to_be_visible()
        page.keyboard.press("Home")
        expect(loc("[data-model-kind=text]")).to_have_attribute("aria-selected", "true")
        passed("AS-MODEL-TABS")

        menu = open_protocol()
        expect(menu.get_by_text("ToAPIs 图片中转", exact=True)).to_have_count(0)
        page.keyboard.press("Escape")
        expect(menu).to_be_hidden()
        fields = {
            "name": "文本回归",
            "endpoint": "https://example.invalid/v1",
            "model": "demo-text",
            "api-key": "offline-placeholder",
        }
        for key, value in fields.items():
            loc("#model-form-" + key).fill(value)
        loc("[data-model-kind=image]").click()
        for key in fields:
            expect(loc("#model-form-" + key)).to_have_value("")
        passed("AS-DRAFT")
        menu = open_protocol()
        preset = menu.get_by_text("ToAPIs 图片中转", exact=True)
        expect(preset).to_be_visible()
        menu.hover()
        page.mouse.wheel(0, 500)
        preset.click()
        expect(loc("#model-form-toapis-resolution-row")).to_be_visible()
        expect(loc("#model-form-protocol")).to_have_value("toapis")
        passed("AS-TYPE")
        loc("[data-model-kind=text]").click()
        expect(loc("#model-form-model")).to_have_value("demo-text")
        expect(loc("#model-form-api-key")).to_have_value("")
        loc("#model-form-api-key").fill("offline-placeholder")
        number = loc("#model-form-text-context-window")
        number.fill("256")
        loc("#btn-save-model").click()
        expect(number).to_be_focused()
        expect(number).to_have_attribute("aria-invalid", "true")
        expect(model.locator(".field-error")).to_contain_text("1024")
        passed("AS-RANGE")
        number.fill("4096")
        expect(model.locator(".field-error")).to_have_count(0)
        loc("#btn-model-management-close-icon").click()

        loc("#btn-open-creation-config-management").click()
        config = loc("#modal-creation-config-management")
        name = loc("#creation-config-package-name")
        style = loc(".creation-config-image-style-card")
        style.first.wait_for(state="attached")
        name.click()
        page.keyboard.press("Tab")
        expect(loc("#creation-config-tab-models")).to_be_focused()
        for key, target in (
            ("ArrowRight", "visual"),
            ("End", "prompts"),
            ("ArrowRight", "models"),
            ("ArrowLeft", "prompts"),
            ("Home", "models"),
            ("ArrowRight", "visual"),
        ):
            page.keyboard.press(key)
            expect(loc("#creation-config-tab-" + target)).to_be_focused()
            expect(loc("#creation-config-panel-" + target)).to_be_visible()
        passed("AS-TABS")

        raw = loc("#creation-config-package-payload")
        loc(".creation-config-image-style-card[aria-checked=false]").first.click()
        template = loc("#creation-config-image-style-template").input_value()
        assert json.loads(raw.input_value())["image_style"]["template_id"] == template
        page.keyboard.press("ArrowRight")
        expect(loc("#creation-config-image-style-template")).not_to_have_value(template)
        expect(loc(".creation-config-image-style-card[aria-checked=true]")).to_be_focused()
        page.keyboard.press("ArrowLeft")
        expect(loc("#creation-config-image-style-template")).to_have_value(template)
        passed("AS-STYLE")

        opener = loc("#btn-creation-config-create-style")
        nested = loc("#modal-creation-config-style")
        body = loc("#creation-config-style-system-content")
        opener.click()
        expect(nested).to_be_visible()
        loc("#btn-creation-config-style-submit").click()
        expect(loc("#creation-config-style-name")).to_be_focused()
        expect(nested.locator(".field-error")).to_have_count(1)
        body.click()
        page.keyboard.press("Escape")
        expect(nested).to_be_hidden()
        expect(config).to_be_visible()
        expect(opener).to_be_focused()
        passed("AS-FOCUS")
        page.keyboard.press("Enter")
        expect(nested).to_be_visible()
        expect(nested.locator(".field-error")).to_have_count(0)
        assert config.evaluate("e=>e.inert") and not nested.evaluate("e=>e.inert")
        loc("#creation-config-style-name").fill(label)
        body.click()
        page.keyboard.type("Warm ")
        page.keyboard.insert_text("留白，蓝色标题")
        expect(body).to_have_value("Warm 留白，蓝色标题")
        upload = nested.locator(".home-file-input-row button")
        submit = loc("#btn-creation-config-style-submit")
        for count in (4, 2):
            with page.expect_file_chooser() as picker:
                upload.click()
            picker.value.set_files([sample_png(i) for i in range(count)])
            if count == 4:
                submit.click()
                expect(nested.locator(".inline-validation-notice")).to_contain_text(
                    "3 张"
                )
                assert not writes
        passed("AS-INPUT")
        with page.expect_response(
            lambda res: (
                res.url.endswith("/project-templates/with-references")
                and res.request.method == "POST"
            )
        ) as saved:
            submit.click()
        assert saved.value.status == 200
        expect(nested).to_be_hidden()
        assert not config.evaluate("e=>e.inert")
        expect(opener).to_be_focused()
        expect(
            loc(".creation-config-image-style-item")
            .filter(has_text=label)
            .get_by_role("radio")
        ).to_have_attribute("aria-checked", "true")

        loc("#creation-config-tab-output").click()
        video = loc("[data-creation-config-output=video]")
        pptx = loc("[data-creation-config-output=pptx]")
        video.check()
        pptx.uncheck()
        video.click()
        expect(video).to_be_checked()
        assert json.loads(raw.input_value())["render"]["output_formats"] == ["video"]
        pptx.check()
        video.uncheck()
        pptx.click()
        expect(pptx).to_be_checked()
        assert json.loads(raw.input_value())["render"]["output_formats"] == ["pptx"]
        passed("AS-FMT")

        expect(loc("#btn-prepare-save-creation-config-as")).to_be_hidden()
        name.fill(label)
        submit = loc("#btn-create-creation-config")
        with page.expect_response(
            lambda res: (
                res.url.endswith("/api/creation-configs")
                and res.request.method == "POST"
            )
        ) as saved:
            submit.click()
        assert saved.value.status == 200
        card = loc(".home-package-edit-by-name").filter(has_text=label)
        card.click()
        expect(card).to_have_attribute("aria-pressed", "true")
        name.fill("未保存草稿")
        video.check()
        loc("#btn-cancel-creation-config-edit").click()
        expect(name).to_have_value(label)
        expect(video).not_to_be_checked()
        expect(pptx).to_be_checked()
        passed("AS-DROP")

        loc(".creation-config-json-editor summary").click()
        valid = raw.input_value()
        invalid = '{"render":'
        raw.fill(invalid)
        load = loc("#btn-creation-config-load-json")
        for button in (load, submit, loc("#btn-prepare-save-creation-config-as")):
            button.click()
            expect(raw).to_have_value(invalid)
            expect(raw).to_have_attribute("aria-invalid", "true")
        passed("AS-JSON")
        changed = json.loads(valid)
        changed["render"]["output_formats"] = ["video"]
        raw.fill(json.dumps(changed, ensure_ascii=False))
        submit.click()
        expect(config.locator(".field-error")).to_contain_text("从 JSON 载入")
        load.click()
        expect(video).to_be_checked()
        expect(pptx).not_to_be_checked()
        assert len(writes) == 2 and not blocked and not errors, (
            writes,
            blocked,
            errors,
        )
        loc("#btn-creation-config-management-close").click()
        loc("#btn-open-creation-config-management").click()
        expect(config).to_be_visible()
        page.keyboard.press("Escape")
        expect(config).to_be_hidden()
        return {"viewport": [width, height], "passed": checks, "localWrites": writes}
    except Exception:
        page.screenshot(path=output / f"{width}-failure.png")
        print("Blocked requests:", blocked, "page errors:", errors, flush=True)
        raise
    finally:
        context.close()


def main():
    url = os.environ["PPT_UI_URL"].rstrip("/")
    if os.environ.get("PPT_UI_ISOLATED") != "1" or urlparse(url).hostname not in {
        "127.0.0.1",
        "localhost",
        "::1",
    }:
        raise ValueError(
            "Use PPT_UI_ISOLATED=1 and an isolated loopback server; this probe creates test styles/packages"
        )
    output = Path(
        os.environ.get("PPT_UI_EVIDENCE", "scratch/settings-regression")
    ).resolve()
    output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get("PPT_UI_CHROME"),
            headless=True,
            args=["--disable-dev-shm-usage"],
        )
        try:
            rows = [
                examine(browser, url, output, w, h)
                for w, h in ((1366, 768), (1024, 650))
            ]
        finally:
            browser.close()
    (output / "checks.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf8"
    )


if __name__ == "__main__":
    main()
