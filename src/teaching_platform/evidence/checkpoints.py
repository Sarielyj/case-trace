"""工程副本与检查点。

P3 要求「原始工程不受副本恢复影响」「恢复后状态可验证」。这个模块只处理文件与
快照层面的记账，不直接改工程：

* :func:`tree_manifest` / :func:`manifest_diff` 证明原工程在执行前后没有变化；
* :func:`capture_checkpoint` 把一次状态读回固化成可比较的检查点；
* :func:`diff_checkpoints` / :func:`verify_restore` 判断恢复是否达到里程碑；
* :func:`restore_actions` 只在六个白名单动作内表达差异，表达不了的差异显式记成缺口。
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

CHECKPOINT_PRE_ACTION = "pre_action"
CHECKPOINT_MILESTONE = "milestone"

#: 四类工程副本。原工程只作只读参照，任何写入都发生在其余三类副本里。
COPY_ORIGINAL = "original"
COPY_INITIAL = "initial"
COPY_WORKING = "working"
COPY_RECOVERY = "recovery"
COPY_KINDS = (COPY_ORIGINAL, COPY_INITIAL, COPY_WORKING, COPY_RECOVERY)

_IGNORED_DIRECTORIES = {
    ".git",
    "Library",
    "Logs",
    "Temp",
    "obj",
    "Build",
    "Builds",
    "UserSettings",
    ".vs",
    ".idea",
    "__pycache__",
}

_SUPPORTED_PRIMITIVES = {"cube", "sphere", "capsule", "cylinder", "plane", "quad"}
_SUPPORTED_COMPONENTS = {"Rigidbody", "BoxCollider", "SphereCollider"}
_POSITION_TOLERANCE = 1e-4


@dataclass(frozen=True)
class Checkpoint:
    checkpoint_id: str
    kind: str
    label: str
    created_at_ms: int
    evidence_sequence: int
    scene_path: str
    objects: tuple[dict[str, Any], ...]
    digest: str = ""
    notes: tuple[str, ...] = field(default_factory=tuple)


def snapshot_objects(state: Mapping[str, Any] | None) -> tuple[dict[str, Any], ...]:
    """把状态载荷归一成按名字排序、可直接比较的对象快照。"""

    if not state:
        return ()

    items: list[dict[str, Any]] = []
    objects = state.get("objects")
    if isinstance(objects, list):
        for item in objects:
            if not isinstance(item, Mapping):
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name:
                continue
            items.append(_normalise_object(item, name))
    else:
        others = state.get("others")
        if isinstance(others, Mapping):
            for name, position in others.items():
                items.append(
                    _normalise_object({"name": str(name), "position": position}, str(name))
                )
        target = state.get("target_name")
        if isinstance(target, str) and target:
            items.append(
                _normalise_object(
                    {
                        "name": target,
                        "global_id": state.get("target_id"),
                        "position": state.get("position"),
                        "components": state.get("components"),
                    },
                    target,
                )
            )

    deduped: dict[str, dict[str, Any]] = {}
    for item in items:
        deduped.setdefault(item["name"], item)
    return tuple(deduped[name] for name in sorted(deduped))


def capture_checkpoint(
    *,
    kind: str,
    state: Mapping[str, Any],
    evidence_sequence: int,
    label: str = "",
    created_at_ms: int | None = None,
    notes: Sequence[str] = (),
) -> Checkpoint:
    objects = snapshot_objects(state)
    scene_path = str(state.get("active_scene") or state.get("scene") or "")
    created = int(created_at_ms if created_at_ms is not None else time.time() * 1000)
    digest = _digest(objects, scene_path)
    checkpoint_id = f"cp-{kind}-{created}-{digest[:8]}"
    return Checkpoint(
        checkpoint_id=checkpoint_id,
        kind=kind,
        label=label or kind,
        created_at_ms=created,
        evidence_sequence=int(evidence_sequence),
        scene_path=scene_path,
        objects=objects,
        digest=digest,
        notes=tuple(notes),
    )


def checkpoint_payload(checkpoint: Checkpoint) -> dict[str, Any]:
    return {
        "checkpoint_id": checkpoint.checkpoint_id,
        "kind": checkpoint.kind,
        "label": checkpoint.label,
        "created_at_ms": checkpoint.created_at_ms,
        "evidence_sequence": checkpoint.evidence_sequence,
        "scene_path": checkpoint.scene_path,
        "objects": [dict(item) for item in checkpoint.objects],
        "digest": checkpoint.digest,
        "notes": list(checkpoint.notes),
    }


def checkpoint_from_payload(payload: Mapping[str, Any]) -> Checkpoint:
    return Checkpoint(
        checkpoint_id=str(payload["checkpoint_id"]),
        kind=str(payload["kind"]),
        label=str(payload.get("label") or payload["kind"]),
        created_at_ms=int(payload["created_at_ms"]),
        evidence_sequence=int(payload.get("evidence_sequence") or 0),
        scene_path=str(payload.get("scene_path") or ""),
        objects=tuple(dict(item) for item in payload.get("objects") or ()),
        digest=str(payload.get("digest") or ""),
        notes=tuple(str(item) for item in payload.get("notes") or ()),
    )


def diff_checkpoints(before: Checkpoint, after: Checkpoint) -> dict[str, Any]:
    """列出两个检查点之间的对象级差异。"""

    old = {item["name"]: item for item in before.objects}
    new = {item["name"]: item for item in after.objects}
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    changed: list[dict[str, Any]] = []

    for name in sorted(set(old) & set(new)):
        left, right = old[name], new[name]
        for field in ("position", "rotation_euler", "scale"):
            if not _same_vector(left.get(field), right.get(field)):
                changed.append(
                    {
                        "name": name,
                        "field": field,
                        "before": left.get(field),
                        "after": right.get(field),
                    }
                )
        for field in ("parent", "material", "active", "primitive"):
            if left.get(field) != right.get(field):
                changed.append(
                    {
                        "name": name,
                        "field": field,
                        "before": left.get(field),
                        "after": right.get(field),
                    }
                )
        left_components = set(left.get("components") or ())
        right_components = set(right.get("components") or ())
        if left_components != right_components:
            changed.append(
                {
                    "name": name,
                    "field": "components",
                    "before": sorted(left_components),
                    "after": sorted(right_components),
                }
            )

    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "scene_changed": before.scene_path != after.scene_path,
        "identical": not added and not removed and not changed and before.scene_path == after.scene_path,
    }


def verify_restore(checkpoint: Checkpoint, state: Mapping[str, Any]) -> dict[str, Any]:
    """核对恢复后的状态是否回到里程碑检查点。"""

    current = capture_checkpoint(
        kind=checkpoint.kind,
        state=state,
        evidence_sequence=checkpoint.evidence_sequence,
        label=checkpoint.label,
    )
    diff = diff_checkpoints(checkpoint, current)
    return {
        "matches": diff["identical"],
        "checkpoint_id": checkpoint.checkpoint_id,
        "current_digest": current.digest,
        "expected_digest": checkpoint.digest,
        "diff": diff,
        "gaps": [] if diff["identical"] else _restore_gaps(diff),
    }


def restore_actions(checkpoint: Checkpoint, state: Mapping[str, Any]) -> dict[str, Any]:
    """用白名单动作表达「从当前状态回到检查点」；表达不了的差异记成缺口。"""

    current_objects = {item["name"]: item for item in snapshot_objects(state)}
    wanted = {item["name"]: item for item in checkpoint.objects}
    actions: list[dict[str, Any]] = []
    gaps: list[str] = []

    for name in sorted(set(wanted) - set(current_objects)):
        item = wanted[name]
        primitive = str(item.get("primitive") or "").lower()
        if primitive not in _SUPPORTED_PRIMITIVES:
            gaps.append(f"missing_object:{name}:primitive_unknown")
            continue
        parameters: dict[str, Any] = {"primitive": primitive, "name": name}
        if item.get("position") is not None:
            parameters["position"] = list(item["position"])
        actions.append(
            {
                "action": "unity.object.create_primitive",
                "target_name": name,
                "parameters": parameters,
                "reason": "检查点里有、当前没有",
            }
        )
        # 创建动作只带位置；旋转与缩放必须再补一次变换，否则新对象只能停在单位姿态。
        post: dict[str, Any] = {}
        if item.get("rotation_euler") is not None and not _same_vector(item["rotation_euler"], [0.0, 0.0, 0.0]):
            post["rotation_euler"] = list(item["rotation_euler"])
        if item.get("scale") is not None and not _same_vector(item["scale"], [1.0, 1.0, 1.0]):
            post["scale"] = list(item["scale"])
        if post:
            post["space"] = "local"
            actions.append(
                {
                    "action": "unity.transform.set",
                    "target_name": name,
                    "parameters": post,
                    "reason": "补齐新建对象的旋转与缩放",
                }
            )

    for name in sorted(set(current_objects) - set(wanted)):
        actions.append(
            {
                "action": "unity.object.delete",
                "target_name": name,
                "parameters": {"name": name},
                "reason": "当前多出来的对象，检查点里没有",
            }
        )

    for name in sorted(set(wanted) & set(current_objects)):
        target = wanted[name]
        actual = current_objects[name]
        parameters: dict[str, Any] = {}
        changed_fields: list[str] = []
        for field, label in (("position", "位置"), ("rotation_euler", "旋转"), ("scale", "缩放")):
            wanted_value = target.get(field)
            if _same_vector(wanted_value, actual.get(field)):
                continue
            if wanted_value is None:
                # 检查点没记录这个字段：不能凭空补一个值，记缺口。
                gaps.append(f"{field}_unknown:{name}")
                continue
            parameters[field] = list(wanted_value)
            changed_fields.append(label)
        if parameters:
            parameters["space"] = "local"
            actions.append(
                {
                    "action": "unity.transform.set",
                    "target_name": name,
                    "parameters": parameters,
                    "reason": "与检查点不一致：" + "、".join(changed_fields),
                }
            )

        target_parent = str(target.get("parent") or "")
        if target_parent != str(actual.get("parent") or ""):
            actions.append(
                {
                    "action": "unity.hierarchy.reparent",
                    "target_name": name,
                    "parameters": {"name": name, "parent_name": target_parent},
                    "reason": "父节点与检查点不一致",
                }
            )

        target_material = target.get("material")
        if target_material and target_material != actual.get("material"):
            actions.append(
                {
                    "action": "unity.material.set",
                    "target_name": name,
                    "parameters": {"name": name, "material": target_material},
                    "reason": "材质与检查点不一致",
                }
            )

        missing = [
            component
            for component in (target.get("components") or ())
            if component in _SUPPORTED_COMPONENTS and component not in (actual.get("components") or ())
        ]
        for component in missing:
            actions.append(
                {
                    "action": "unity.component.add",
                    "target_name": name,
                    "parameters": {"component_type": component},
                    "reason": "组件与检查点不一致",
                }
            )
        unsupported = [
            component
            for component in (target.get("components") or ())
            if component not in _SUPPORTED_COMPONENTS
            and component not in (actual.get("components") or ())
        ]
        if unsupported:
            gaps.append(f"component_unsupported:{name}:{','.join(sorted(unsupported))}")

    return {
        "checkpoint_id": checkpoint.checkpoint_id,
        "actions": actions,
        "gaps": gaps,
        "expressible": not gaps,
    }


# ---------------------------------------------------------------- 文件清单


def tree_manifest(
    root: str | Path,
    *,
    patterns: Sequence[str] = ("*.unity", "*.cs", "*.asmdef", "*.json", "*.meta"),
    max_files: int = 20000,
) -> dict[str, str]:
    """给工程里会影响执行语义的文件建内容哈希清单。"""

    base = Path(root)
    if base.is_file():
        raise NotADirectoryError(str(base))
    if not base.is_dir():
        # 目录不存在时返回空清单：调用方必须把「没有清单」当缺口，而不是当「没有变化」。
        return {}

    manifest: dict[str, str] = {}
    for path in _iter_files(base, patterns):
        relative = path.relative_to(base).as_posix()
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        manifest[relative] = digest.hexdigest()
        if len(manifest) >= max_files:
            break
    return dict(sorted(manifest.items()))


def manifest_diff(before: Mapping[str, str], after: Mapping[str, str]) -> dict[str, Any]:
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(name for name in set(before) & set(after) if before[name] != after[name])
    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "identical": not added and not removed and not changed,
        "file_count": len(after),
    }


def project_copy_plan(
    *,
    original_root: str | Path,
    copies_root: str | Path,
) -> dict[str, Any]:
    """四类工程副本的落点；原工程只读，恢复只在副本里发生。"""

    copies = Path(copies_root)
    roots = {
        COPY_ORIGINAL: Path(original_root),
        COPY_INITIAL: copies / "initial",
        COPY_WORKING: copies / "working",
        COPY_RECOVERY: copies / "recovery",
    }
    return {
        "roots": {kind: str(path) for kind, path in roots.items()},
        "writable": sorted(kind for kind in roots if kind != COPY_ORIGINAL),
        "original_untouched_rule": "任何恢复与重跑只允许在 initial/working/recovery 中进行",
    }


COPY_SUBDIRECTORIES: tuple[str, ...] = ("Assets", "Packages", "ProjectSettings")

# 副本清单要覆盖会改变工程语义的资源类型。只列 *.unity/*.cs/*.json/*.meta 会漏掉
# 材质、预制体、动画与美术资源，"复制后清单相同"就变成一句空话。
PROJECT_MANIFEST_PATTERNS: tuple[str, ...] = (
    "*.unity",
    "*.prefab",
    "*.mat",
    "*.asset",
    "*.anim",
    "*.controller",
    "*.overrideController",
    "*.physicMaterial",
    "*.spriteatlas",
    "*.lighting",
    "*.cs",
    "*.asmdef",
    "*.asmref",
    "*.shader",
    "*.shadergraph",
    "*.compute",
    "*.uxml",
    "*.uss",
    "*.json",
    "*.meta",
    "*.txt",
    "*.md",
    "*.ttf",
    "*.otf",
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.tga",
    "*.wav",
    "*.mp3",
    "*.mp4",
    "*.fbx",
    "*.obj",
)


def external_file_dependencies(manifest_path: str | Path) -> list[str]:
    """列出 `Packages/manifest.json` 里指向本机绝对路径的 `file:` 依赖。

    这类依赖让副本并不真正独立：换一台机器或换一个目录就装不上。
    """

    import json

    path = Path(manifest_path)
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    dependencies = payload.get("dependencies") if isinstance(payload, Mapping) else None
    if not isinstance(dependencies, Mapping):
        return []
    return sorted(
        f"{name}={value}"
        for name, value in dependencies.items()
        if isinstance(value, str) and value.startswith("file:")
    )


def copy_project_tree(
    *,
    source_root: str | Path,
    target_root: str | Path,
    subdirectories: Iterable[str] = COPY_SUBDIRECTORIES,
    overwrite: bool = False,
) -> dict[str, Any]:
    """把工程复制成可打开的副本：只带 Assets／Packages／ProjectSettings。

    ``Library`` 与 ``Logs`` 这类缓存不复制——它们会重新生成，复制只会把上一次的
    编辑状态带进"初始副本"，让预演失去意义。目标已存在且 ``overwrite=False`` 时
    直接报错，避免悄悄覆盖别人正在用的副本。
    """

    import shutil

    source = Path(source_root)
    target = Path(target_root)
    if not source.is_dir():
        raise ValueError(f"源工程不存在：{source}")
    if target.exists() and any(target.iterdir()) and not overwrite:
        raise FileExistsError(f"目标副本已存在且非空：{target}")

    copied: list[str] = []
    missing: list[str] = []
    target.mkdir(parents=True, exist_ok=True)
    for name in subdirectories:
        origin = source / name
        if not origin.is_dir():
            missing.append(name)
            continue
        if (target / name).exists() and overwrite:
            shutil.rmtree(target / name)
        shutil.copytree(
            origin,
            target / name,
            ignore=shutil.ignore_patterns(
                "Library",
                "Temp",
                "Logs",
                "obj",
                "Build",
                "Builds",
                "UserSettings",
                ".vs",
                ".idea",
                "__pycache__",
                "*.csproj",
                "*.sln",
            ),
            dirs_exist_ok=True,
        )
        copied.append(name)

    manifest = tree_manifest(target, patterns=PROJECT_MANIFEST_PATTERNS)
    source_manifest: dict[str, str] = {}
    target_manifest: dict[str, str] = {}
    for name in copied:
        source_manifest.update(
            {f"{name}/{key}": value for key, value in tree_manifest(source / name, patterns=PROJECT_MANIFEST_PATTERNS).items()}
        )
        target_manifest.update(
            {f"{name}/{key}": value for key, value in tree_manifest(target / name, patterns=PROJECT_MANIFEST_PATTERNS).items()}
        )
    return {
        "source_root": str(source),
        "target_root": str(target),
        "copied": copied,
        "missing": missing,
        "file_count": len(manifest),
        "manifest": manifest,
        # 只给副本清单无法证明"复制完整"：必须与源工程逐文件比对。
        "manifest_check": manifest_diff(source_manifest, target_manifest),
        "external_file_dependencies": external_file_dependencies(target / "Packages" / "manifest.json"),
    }


def materialise_copies(
    *,
    original_root: str | Path,
    copies_root: str | Path,
    kinds: Iterable[str] = (COPY_INITIAL, COPY_WORKING),
    overwrite: bool = False,
) -> dict[str, Any]:
    """按四类副本的落点真正复制出初始／工作面副本（原工程永远不复制、不写）。"""

    plan = project_copy_plan(original_root=original_root, copies_root=copies_root)
    roots = plan["roots"]
    made: dict[str, Any] = {}
    for kind in kinds:
        if kind == COPY_ORIGINAL:
            raise ValueError("原工程不允许作为副本复制目标")
        target = roots.get(kind)
        if not target:
            raise ValueError(f"未知副本类型：{kind}")
        made[kind] = copy_project_tree(source_root=original_root, target_root=target, overwrite=overwrite)
    return {"plan": plan, "copies": made}


def _iter_files(base: Path, patterns: Iterable[str]) -> Iterable[Path]:
    wanted = tuple(patterns)
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        if any(part in _IGNORED_DIRECTORIES for part in path.relative_to(base).parts[:-1]):
            continue
        if any(path.match(pattern) for pattern in wanted):
            yield path


def _normalise_object(item: Mapping[str, Any], name: str) -> dict[str, Any]:
    return {
        "name": name,
        "global_id": str(item.get("global_id") or item.get("target_id") or ""),
        "path": str(item.get("path") or ""),
        "parent": str(item.get("parent") or ""),
        "position": _vector(item.get("position")),
        "rotation_euler": _vector(item.get("rotation_euler")),
        "scale": _vector(item.get("scale")),
        "components": tuple(sorted(str(value) for value in (item.get("components") or ()))),
        "active": bool(item.get("active", True)),
        "primitive": str(item.get("primitive") or ""),
        "material": _material_name(item.get("material")),
    }


def _material_name(value: Any) -> str | None:
    """材质只记名字：颜色与贴图属于内容细节，比较时无法稳定归一，留给缺口。"""

    if isinstance(value, Mapping):
        name = value.get("name") or value.get("material")
        return str(name) if name else None
    if isinstance(value, str) and value:
        return value
    return None


def _vector(value: Any) -> list[float] | None:
    if isinstance(value, (list, tuple)) and len(value) == 3:
        try:
            return [float(item) for item in value]
        except (TypeError, ValueError):
            return None
    return None


def _same_vector(left: Any, right: Any) -> bool:
    if left is None and right is None:
        return True
    if left is None or right is None:
        return False
    return all(abs(float(a) - float(b)) <= _POSITION_TOLERANCE for a, b in zip(left, right))


def _digest(objects: Sequence[Mapping[str, Any]], scene_path: str) -> str:
    canonical = json.dumps(
        {"objects": [dict(item) for item in objects], "scene": scene_path},
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _restore_gaps(diff: Mapping[str, Any]) -> list[str]:
    gaps: list[str] = []
    for name in diff.get("added") or ():
        gaps.append(f"unexpected_object:{name}")
    for name in diff.get("removed") or ():
        gaps.append(f"missing_object:{name}")
    for item in diff.get("changed") or ():
        gaps.append(f"{item['field']}_mismatch:{item['name']}")
    if diff.get("scene_changed"):
        gaps.append("active_scene_mismatch")
    return gaps
