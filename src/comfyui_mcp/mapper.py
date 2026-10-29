"""Workflow template mapper (design doc §4).

A template is a pair of files:
  - ``<name>.api.json``: graph exported from ComfyUI with "Save (API Format)"
  - ``<name>.yaml``:     which node input each LLM-facing parameter maps to

Nodes are referenced by ``_meta.title`` first, falling back to ``class_type#n``,
so re-saving the graph in ComfyUI (which renumbers node IDs) does not break mappings.
"""

from __future__ import annotations

import copy
import json
import random
from pathlib import Path
from typing import Any

import yaml

JSON_TYPES = {"string", "integer", "number", "boolean"}


class TemplateError(ValueError):
    pass


class WorkflowTemplate:
    def __init__(self, yaml_path: Path):
        self.path = yaml_path
        self.spec: dict = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        self.name: str = self.spec["name"]
        self.description: str = self.spec.get("description", "")
        self.graph: dict = json.loads(
            (yaml_path.parent / self.spec["graph"]).read_text(encoding="utf-8")
        )
        self.params: dict[str, dict] = self.spec["params"]
        self.outputs: list[dict] = self.spec.get("outputs", [])
        self._index = self._build_index()
        self._validate_targets()

    # --- node lookup ----------------------------------------------------
    def _build_index(self) -> dict[str, str]:
        """Index node IDs by both '_meta.title' and 'class_type#n'."""
        index: dict[str, str] = {}
        counter: dict[str, int] = {}
        for node_id, node in self.graph.items():
            cls = node["class_type"]
            n = counter.get(cls, 0)
            counter[cls] = n + 1
            index[f"{cls}#{n}"] = node_id
            title = node.get("_meta", {}).get("title")
            if title:
                index[title] = node_id
        return index

    def resolve(self, ref: str) -> str:
        try:
            return self._index[ref]
        except KeyError:
            raise TemplateError(
                f"노드 '{ref}' 를 찾을 수 없습니다. 사용 가능: {sorted(self._index)}"
            ) from None

    def _validate_targets(self) -> None:
        """Surface mapping mistakes at server start, not at the first tool call."""
        for name, p in self.params.items():
            if p.get("type") not in JSON_TYPES:
                raise TemplateError(f"{self.name}.{name}: 지원하지 않는 type '{p.get('type')}'")
            node_id = self.resolve(p["target"]["node"])
            inp = p["target"]["input"]
            if inp not in self.graph[node_id]["inputs"]:
                raise TemplateError(f"{self.name}.{name}: 노드에 입력 '{inp}' 가 없습니다")
        if not self.outputs:
            raise TemplateError(f"{self.name}: outputs 가 비어 있습니다")
        for o in self.outputs:
            self.resolve(o["node"])

    # --- JSON Schema ----------------------------------------------------
    def input_schema(self, choices: dict[str, list[str]] | None = None) -> dict:
        props, required = {}, []
        for name, p in self.params.items():
            prop: dict[str, Any] = {"type": p["type"]}
            for k in ("description", "default"):
                if k in p:
                    prop[k] = p[k]
            if "min" in p:
                prop["minimum"] = p["min"]
            if "max" in p:
                prop["maximum"] = p["max"]
            if choices and choices.get(name):
                prop["enum"] = choices[name]
            props[name] = prop
            if p.get("required"):
                required.append(name)
        return {"type": "object", "properties": props, "required": required}

    # --- substitution ---------------------------------------------------
    def render(self, args: dict[str, Any]) -> dict:
        """Return a new graph with parameters applied. The template is never mutated."""
        unknown = set(args) - set(self.params)
        if unknown:
            raise TemplateError(f"알 수 없는 파라미터 {sorted(unknown)}. 사용 가능: {list(self.params)}")
        graph = copy.deepcopy(self.graph)
        for name, p in self.params.items():
            value = args.get(name, p.get("default"))
            if value is None:
                if p.get("required"):
                    raise TemplateError(f"필수 파라미터 '{name}' 가 없습니다")
                continue
            value = self._coerce(name, p, value)
            node_id = self.resolve(p["target"]["node"])
            graph[node_id]["inputs"][p["target"]["input"]] = value
        return graph

    @staticmethod
    def _coerce(name: str, p: dict, value: Any) -> Any:
        if name == "seed" and value == -1:
            return random.randint(0, 2**32 - 1)
        try:
            if p["type"] == "integer":
                value = int(value)
                step = p.get("step")
                if step:
                    value -= value % step  # e.g. align latent size to 64
            elif p["type"] == "number":
                value = float(value)
            elif p["type"] == "boolean":
                value = bool(value)
            else:
                value = str(value)
        except (TypeError, ValueError):
            raise TemplateError(f"'{name}' 는 {p['type']} 이어야 합니다 (받은 값: {value!r})") from None
        if "min" in p:
            value = max(p["min"], value)
        if "max" in p:
            value = min(p["max"], value)
        return value

    def applied_values(self, graph: dict) -> dict[str, Any]:
        """Read parameter values back from a rendered graph (e.g. the resolved random seed)."""
        out = {}
        for name, p in self.params.items():
            node_id = self.resolve(p["target"]["node"])
            out[name] = graph[node_id]["inputs"].get(p["target"]["input"])
        return out

    def output_node_ids(self) -> list[str]:
        return [self.resolve(o["node"]) for o in self.outputs]

    def node_titles(self) -> dict[str, str]:
        return {
            nid: n.get("_meta", {}).get("title", n["class_type"]) for nid, n in self.graph.items()
        }


def load_templates(folder: Path) -> dict[str, WorkflowTemplate]:
    return {t.name: t for t in (WorkflowTemplate(p) for p in sorted(folder.glob("*.yaml")))}
