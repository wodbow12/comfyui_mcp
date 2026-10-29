import json

import pytest

from comfyui_mcp.mapper import TemplateError, WorkflowTemplate, load_templates

from .conftest import WORKFLOWS


@pytest.fixture
def t():
    return WorkflowTemplate(WORKFLOWS / "txt2img_sdxl.yaml")


def test_loads_all_templates():
    assert set(load_templates(WORKFLOWS)) == {"txt2img_sdxl", "img2img_sdxl"}


def test_index_by_title_and_class_ordinal(t):
    assert t.resolve("Positive Prompt") == "6"
    assert t.resolve("Negative Prompt") == "7"
    assert t.resolve("CLIPTextEncode#0") == "6"
    assert t.resolve("CLIPTextEncode#1") == "7"
    with pytest.raises(TemplateError, match="사용 가능"):
        t.resolve("Nope")


def test_render_puts_values_into_mapped_nodes(t):
    g = t.render({"prompt": "a red fox", "width": 768, "seed": 42, "cfg": 7})
    assert g["6"]["inputs"]["text"] == "a red fox"
    assert g["7"]["inputs"]["text"] == "blurry, lowres, watermark"  # default applied
    assert g["5"]["inputs"]["width"] == 768
    assert g["3"]["inputs"]["seed"] == 42
    assert g["3"]["inputs"]["cfg"] == 7.0 and isinstance(g["3"]["inputs"]["cfg"], float)
    # links are untouched
    assert g["3"]["inputs"]["model"] == ["4", 0]


def test_render_does_not_mutate_template(t):
    before = json.dumps(t.graph, sort_keys=True)
    t.render({"prompt": "x", "width": 512})
    assert json.dumps(t.graph, sort_keys=True) == before


def test_step_alignment_and_clamping(t):
    g = t.render({"prompt": "x", "width": 1000, "height": 9999, "steps": 0})
    assert g["5"]["inputs"]["width"] == 960  # floor to 64
    assert g["5"]["inputs"]["height"] == 2048  # clamp max
    assert g["3"]["inputs"]["steps"] == 1  # clamp min


def test_random_seed_when_minus_one(t):
    seeds = {t.render({"prompt": "x"})["3"]["inputs"]["seed"] for _ in range(5)}
    assert len(seeds) > 1 and all(0 <= s < 2**32 for s in seeds)


def test_missing_required_and_unknown_params(t):
    with pytest.raises(TemplateError, match="필수 파라미터 'prompt'"):
        t.render({})
    with pytest.raises(TemplateError, match="알 수 없는 파라미터"):
        t.render({"prompt": "x", "sampler": "euler"})
    with pytest.raises(TemplateError, match="integer"):
        t.render({"prompt": "x", "width": "wide"})


def test_input_schema(t):
    s = t.input_schema({"checkpoint": ["a.safetensors", "b.safetensors"]})
    assert s["required"] == ["prompt"]
    assert s["properties"]["width"] == {
        "type": "integer", "description": "가로 px (64 단위로 내림 정렬)", "default": 1024,
        "minimum": 512, "maximum": 2048,
    }
    assert s["properties"]["checkpoint"]["enum"] == ["a.safetensors", "b.safetensors"]


def test_applied_values_reports_resolved_seed(t):
    g = t.render({"prompt": "x"})
    assert t.applied_values(g)["seed"] == g["3"]["inputs"]["seed"] != -1


def test_bad_target_fails_at_load(tmp_path):
    (tmp_path / "g.api.json").write_text((WORKFLOWS / "txt2img_sdxl.api.json").read_text("utf-8"), "utf-8")
    (tmp_path / "bad.yaml").write_text(
        "name: bad\ngraph: g.api.json\nparams:\n  p:\n    type: string\n"
        "    target: { node: 'KSampler', input: not_an_input }\noutputs:\n  - node: 'Save Image'\n",
        "utf-8",
    )
    with pytest.raises(TemplateError, match="not_an_input"):
        WorkflowTemplate(tmp_path / "bad.yaml")


def test_title_mapping_survives_node_renumbering(tmp_path):
    """Re-saving in ComfyUI renumbers node IDs; title-based mapping must still work."""
    g = json.loads((WORKFLOWS / "txt2img_sdxl.api.json").read_text("utf-8"))
    remap = {old: str(int(old) + 100) for old in g}
    renumbered = {}
    for old, node in g.items():
        node = json.loads(json.dumps(node))
        for k, v in node["inputs"].items():
            if isinstance(v, list) and len(v) == 2 and v[0] in remap:
                node["inputs"][k] = [remap[v[0]], v[1]]
        renumbered[remap[old]] = node
    (tmp_path / "txt2img_sdxl.api.json").write_text(json.dumps(renumbered), "utf-8")
    (tmp_path / "txt2img_sdxl.yaml").write_text((WORKFLOWS / "txt2img_sdxl.yaml").read_text("utf-8"), "utf-8")
    t2 = WorkflowTemplate(tmp_path / "txt2img_sdxl.yaml")
    assert t2.render({"prompt": "fox"})["106"]["inputs"]["text"] == "fox"
