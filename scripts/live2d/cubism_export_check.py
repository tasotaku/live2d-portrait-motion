# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.20,<2"]
# ///
"""Read the editable exports produced by PSD2Live without opening Cubism Editor."""

import argparse
import json
import math
import os
import struct
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath


@dataclass(frozen=True)
class ExpectedKey:
    parameter: str
    frame: int
    value: float


class ExportError(ValueError):
    pass


@dataclass(frozen=True)
class ArchiveEntry:
    offset: int
    size: int
    obfuscated: bool
    compression: int


MAX_XML_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
FREE_ATLAS_EDGE = 2048


def filesystem_path(path: Path) -> Path:
    if os.name != "nt":
        return path
    # Use the Windows extended-length spelling for I/O, keeping the resolved
    # path for filename and containing-folder comparisons.
    name = str(path)
    if name.startswith(("\\\\?\\", "\\\\.\\")):
        return path
    if name.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + name[2:])
    return Path("\\\\?\\" + name)


def read_archive(path: Path) -> tuple[bytes, bytes, dict[str, ArchiveEntry]]:
    # AI_NOTE: Read the CAFF table using the Umamo format documentation.
    # https://docs.umamo.org/format/CMO3.md#1-container-caff
    with filesystem_path(path).open("rb") as stream:
        archive = stream.read(MAX_ARCHIVE_BYTES + 1)
    if len(archive) > MAX_ARCHIVE_BYTES or archive[:4] != b"CAFF" or len(archive) < 58:
        raise ExportError(f"{path.name} is not a supported CAFF archive")

    key = struct.unpack_from(">I", archive, 14)[0]
    count = struct.unpack_from(">I", archive, 54)[0] ^ key
    if count > 10_000:
        raise ExportError(f"{path.name} has an invalid CAFF file table")
    xor = bytes(number ^ (key & 255) for number in range(256))
    position = 58

    def table_string() -> str:
        # AI_NOTE: CAFF strings use a big-endian, 7-bit continuation length.
        nonlocal position
        length = 0
        for _ in range(4):
            byte = xor[archive[position]]
            position += 1
            length = (length << 7) | (byte & 127)
            if byte < 128:
                end = position + length
                if end > len(archive):
                    break
                value = archive[position:end].translate(xor).decode("utf-8")
                position = end
                return value
        raise ExportError("Invalid CAFF string length")

    entries: dict[str, ArchiveEntry] = {}
    for _ in range(count):
        entry = table_string()
        table_string()
        offset, size, obfuscated, compression = struct.unpack_from(">4xIIBB", archive, position)
        offset ^= key
        size ^= key
        position += 22
        if entry in entries or offset + size > len(archive):
            raise ExportError(f"Invalid CAFF entry {entry}")
        entries[entry] = ArchiveEntry(offset, size, bool(xor[obfuscated]), xor[compression])
    if any(entry.offset < position for entry in entries.values()):
        raise ExportError("CAFF file contents overlap the file table")
    return archive, xor, entries


def read_archive_entry(archive: bytes, xor: bytes, entry: ArchiveEntry, *, limit: int,
                       header_only: bool = False) -> bytes:
    # AI_NOTE: PNG dimensions require only the IHDR header. XML must be complete and size bounded.
    size = min(entry.size, limit) if header_only and entry.compression == 16 else entry.size
    raw = archive[entry.offset:entry.offset + size]
    if entry.obfuscated:
        raw = raw.translate(xor)
    if entry.compression == 16:
        if len(raw) > limit:
            raise ExportError("CAFF entry exceeds the read limit")
        return raw
    if entry.compression not in (33, 37) or raw[:4] != b"PK\x03\x04" or len(raw) < 30:
        raise ExportError("Unsupported CAFF compression")
    method = struct.unpack_from("<H", raw, 8)[0]
    name_length, extra_length = struct.unpack_from("<HH", raw, 26)
    payload_start = 30 + name_length + extra_length
    if method != 8 or payload_start >= len(raw):
        raise ExportError("Invalid CAFF deflate stream")
    inflater = zlib.decompressobj(-zlib.MAX_WBITS)
    output = inflater.decompress(raw[payload_start:], limit + int(not header_only))
    if not header_only and (not inflater.eof or len(output) > limit):
        raise ExportError("CAFF entry is too large or truncated")
    return output


def archive_xml(archive: bytes, xor: bytes, entries: dict[str, ArchiveEntry]) -> ET.Element:
    # AI_NOTE: Parse metadata without resolving custom XML entities or external files.
    if "main.xml" not in entries:
        raise ExportError("CAFF archive has no main.xml")
    raw = read_archive_entry(archive, xor, entries["main.xml"], limit=MAX_XML_BYTES)
    if b"<!ENTITY" in raw:
        raise ExportError("Custom entities are unsupported in CAFF main.xml")
    return ET.fromstring(raw)


def required(node: ET.Element, query: str) -> ET.Element:
    # AI_NOTE: Fail closed when an export uses a graph shape this reader cannot verify.
    match = node.find(query)
    if match is None:
        raise ExportError(f"Missing {query} under {node.tag}")
    return match


def field(node: ET.Element, name: str) -> str:
    # AI_NOTE: XStream stores primitive field values either in an attribute or in text.
    child = required(node, f"*[@xs.n='{name}']")
    return child.get("v", child.text or "")


def resolve(node: ET.Element, identities: dict[str, ET.Element]) -> ET.Element:
    # AI_NOTE: Follow a file-local graph reference, never an external file.
    identity = node.get("xs.ref")
    if identity is None:
        return node
    if identity not in identities:
        raise ExportError(f"Unresolved {node.tag} reference {identity}")
    return identities[identity]


def read_animation(root: ET.Element) -> tuple[list[str], str, list[dict]]:
    # AI_NOTE: Follow animation -> scenes -> model tracks so keys cannot be attributed to a wrong scene.
    identities = {node.attrib["xs.id"]: node for node in root.iter() if "xs.id" in node.attrib}
    animation = next((node for node in root.iter("CAnimation") if node.find("*[@xs.n='_scenes']") is not None), None)
    if animation is None:
        raise ExportError("Missing CAN3 animation")

    links = sorted({node.text or node.attrib.get("v", "") for node in root.findall(".//CResource_Linked_Model//file[@xs.n='srcFile']")})
    default = resolve(required(animation, "CSceneSource[@xs.n='currentScene']"), identities)
    scenes = []
    for ref in required(animation, "*[@xs.n='_scenes']").findall("CSceneSource"):
        scene = resolve(ref, identities)
        movie = required(scene, "*[@xs.n='movieInfo']")
        curves: dict[str, dict[int, float]] = {}
        for track_ref in scene.findall("*[@xs.n='trackSourceSet']/*[@xs.n='_sources']/CMvTrack_Live2DModel_Source"):
            track = resolve(track_ref, identities)
            effect = resolve(required(track, "CMvEffect_Live2DParameter[@xs.n='keyParamEffect']"), identities)
            for attr_ref in effect.findall("*[@xs.n='super']/*[@xs.n='attrList']/CMvAttrF"):
                attr = resolve(attr_ref, identities)
                info = required(attr, "*[@xs.n='super']")
                raw_id = required(info, "CAttrId[@xs.n='id']").get("idstr", "")
                if not raw_id.startswith("live2dParam_"):
                    continue
                parameter = raw_id.removeprefix("live2dParam_")
                if parameter in curves:
                    raise ExportError(f"Multiple tracks with parameter {parameter}")
                anchors: dict[int, float] = {}
                for anchor in attr.findall("*[@xs.n='valueData']/*[@xs.n='points']/CBezierPt/*[@xs.n='anchor']"):
                    frame = int(field(anchor, "pos"))
                    value = float(field(anchor, "doubleValue"))
                    if frame in anchors or not math.isfinite(value):
                        raise ExportError(f"Invalid anchor for {parameter} at frame {frame}")
                    anchors[frame] = value
                if anchors:
                    curves[parameter] = anchors
        scenes.append({"name": field(scene, "sceneName"), "fps": float(field(movie, "fps")),
                       "duration_frames": int(field(movie, "duration")), "curves": curves})
    return links, field(default, "sceneName"), scenes


def atlas_pages(archive: bytes, xor: bytes, entries: dict[str, ArchiveEntry]) -> list[dict[str, int]]:
    # AI_NOTE: Check both the CMO3 declarations and the embedded PNG headers.
    root = archive_xml(archive, xor, entries)
    pages = []
    identities = {node.attrib["xs.id"]: node for node in root.iter() if "xs.id" in node.attrib}
    for ref in root.findall("./main/CModelSource/*[@xs.n='textureManager']/*[@xs.n='_textureAtlases']/CTextureAtlas"):
        page = resolve(ref, identities)
        width, height = int(field(page, "width")), int(field(page, "height"))
        if min(width, height) <= 0:
            raise ExportError("CMO3 texture atlas has invalid dimensions")
        cached = resolve(required(page, "CImageResource[@xs.n='cachedAtlasImage']"), identities)
        file = required(cached, "file[@xs.n='imageFileBuf']").get("path", "")
        if file not in entries:
            raise ExportError("CMO3 texture atlas is missing its embedded image")
        png = read_archive_entry(archive, xor, entries[file], limit=24, header_only=True)
        if len(png) != 24 or png[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
            raise ExportError("CMO3 texture atlas does not contain a readable PNG")
        if struct.unpack_from(">II", png, 16) != (width, height):
            raise ExportError("CMO3 texture atlas dimensions disagree with the embedded PNG")
        pages.append({"width": width, "height": height})
    if not pages:
        raise ExportError("CMO3 does not declare any readable texture atlas pages")
    return pages


def read_runtime_keys(path: Path) -> tuple[float, dict[str, list[tuple[float, float]]]]:
    # AI_NOTE: Motion3 stores seconds/value anchors and optional Bézier handles in a flat segment stream.
    # https://github.com/Live2D/CubismSpecs/blob/master/FileFormats/motion3.json.md
    source = filesystem_path(path)
    if not path.name.lower().endswith(".motion3.json") or source.stat().st_size > MAX_XML_BYTES:
        raise ExportError("Expected a Cubism .motion3.json export")
    document = json.loads(source.read_text(encoding="utf-8-sig"))
    fps = float(document["Meta"]["Fps"])
    if document["Version"] != 3 or not math.isfinite(fps) or fps <= 0:
        raise ExportError("Invalid Motion3 version or FPS")
    curves: dict[str, list[tuple[float, float]]] = {}
    for track in document["Curves"]:
        if track["Target"] != "Parameter":
            continue
        parameter = track["Id"]
        segments = track["Segments"]
        if parameter in curves or not isinstance(segments, list) or len(segments) < 2:
            raise ExportError(f"Invalid Motion3 parameter curve {parameter}")
        anchors = [(float(segments[0]), float(segments[1]))]
        index = 2
        while index < len(segments):
            kind = segments[index]
            if kind not in (0, 1, 2, 3):
                raise ExportError(f"Unknown Motion3 segment type {kind}")
            index += 7 if kind == 1 else 3
            if index > len(segments):
                raise ExportError(f"Truncated Motion3 parameter curve {parameter}")
            anchors.append((float(segments[index - 2]), float(segments[index - 1])))
        if not all(math.isfinite(second) and math.isfinite(value) for second, value in anchors):
            raise ExportError(f"Non-finite Motion3 key for {parameter}")
        curves[parameter] = anchors
    return fps, curves


def compare_runtime_keys(scene: dict, path: Path) -> dict:
    # AI_NOTE: Compare exported anchor positions in CAN3 frames, retaining the unrounded SDK seconds for diagnosis.
    runtime_fps, runtime_curves = read_runtime_keys(path)
    editor_curves = scene["curves"]
    issues = []
    if not math.isclose(scene["fps"], runtime_fps, abs_tol=1e-6):
        issues.append({"editor_fps": scene["fps"], "runtime_fps": runtime_fps})
    for parameter in sorted(editor_curves.keys() | runtime_curves.keys()):
        editor = sorted(editor_curves.get(parameter, {}).items())
        runtime = runtime_curves.get(parameter, [])
        if len(editor) != len(runtime):
            issues.append({"parameter": parameter, "editor_key_count": len(editor), "runtime_key_count": len(runtime)})
            continue
        for (frame, value), (seconds, runtime_value) in zip(editor, runtime):
            runtime_frame = seconds * scene["fps"]
            if abs(runtime_frame - frame) > 0.001 or abs(runtime_value - value) > 1e-5:
                issues.append({"parameter": parameter, "editor_frame": frame, "editor_value": value,
                               "runtime_seconds": seconds, "runtime_frame": round(runtime_frame, 6),
                               "runtime_value": runtime_value})
    return {"ok": not issues, "fps": runtime_fps, "mismatch_count": len(issues), "examples": issues[:12]}


def verify_export(cmo3_path: str, can3_path: str, expected_keys: list[ExpectedKey] | None = None,
                  expect_free_atlas: bool = True, expect_single_scene: bool = True,
                  expected_default_scene: str | None = None, motion3_path: str | None = None) -> dict[str, object]:
    # AI_NOTE: The checks use the supplied pair only. No source files, app state, or project settings are changed.
    model, animation = (Path(name).resolve() for name in (cmo3_path, can3_path))
    try:
        if model.suffix.lower() != ".cmo3" or animation.suffix.lower() != ".can3":
            raise ExportError("Pass a .cmo3 file and its .can3 pair")
        pages = atlas_pages(*read_archive(model))
        links, default, scenes = read_animation(archive_xml(*read_archive(animation)))
    except (OSError, ValueError, IndexError, struct.error, ET.ParseError, zlib.error) as exc:
        return {"ok": False, "errors": [str(exc)], "cubism_editor_save": "not_checked"}

    errors = []
    if model.parent != animation.parent or len(links) != 1 or len(PureWindowsPath(links[0]).parts) != 1 or links[0] != model.name:
        errors.append("CAN3 must link the supplied CMO3 by its filename in the same folder")
    if expect_free_atlas and (len(pages) != 1 or any(max(page.values()) > FREE_ATLAS_EDGE for page in pages)):
        errors.append("FREE atlas requires one texture of at most 2048 by 2048 pixels")
    if expect_single_scene and len(scenes) != 1:
        errors.append(f"Expected one deliverable scene, found {len(scenes)}")
    if expected_default_scene is not None and default != expected_default_scene:
        errors.append(f"Expected default scene {expected_default_scene}, got {default}")
    matching = [scene for scene in scenes if scene["name"] == default]
    actual_keys = []
    runtime_alignment = None
    if len(matching) != 1:
        errors.append("Default scene does not resolve unambiguously to the animation's scene list")
    else:
        scene = matching[0]
        if not scene["curves"]:
            errors.append("Default scene has no readable parameter keys")
        for expected in expected_keys or []:
            parameter, frame, value = expected.parameter, expected.frame, expected.value
            actual = scene["curves"].get(parameter, {}).get(frame)
            actual_keys.append({"parameter": parameter, "frame": frame, "expected": value, "actual": actual})
            if actual is None or not math.isclose(actual, value, abs_tol=1e-5):
                errors.append(f"{parameter} at frame {frame}: expected {value}, got {actual}")
        if motion3_path is not None:
            try:
                runtime_alignment = compare_runtime_keys(scene, Path(motion3_path).resolve())
                if not runtime_alignment["ok"]:
                    errors.append(f"CAN3 and Motion3 have {runtime_alignment['mismatch_count']} key alignment differences")
            except (OSError, KeyError, TypeError, ValueError) as exc:
                errors.append(f"Motion3 key alignment could not be checked: {exc}")
    return {"ok": not errors, "errors": errors, "atlas_pages": pages, "model_links": links,
            "default_scene": default, "scenes": [{**scene, "curves": {key: len(values) for key, values in scene["curves"].items()}} for scene in scenes],
            "keys": actual_keys, "motion3_alignment": runtime_alignment, "cubism_editor_save": "not_checked"}


def run_mcp() -> None:
    # AI_NOTE: Both CLI and MCP use the same validator so their checks and output agree.
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("cubism-export-check")
    server.tool(
        description="Read a PSD2Live CMO3/CAN3 pair without a desktop. Check the FREE atlas, model link, default scene and frame keys. Pass motion3_path to compare the editor and runtime key anchors. Cubism Editor save status remains unverified.",
        structured_output=True,
    )(verify_export)
    server.run()


def main() -> int:
    # AI_NOTE: The standalone entry point is usable for deterministic checks without any MCP dependency.
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cmo3_path", nargs="?")
    parser.add_argument("can3_path", nargs="?")
    parser.add_argument("--keys", type=json.loads, help="JSON list of parameter, frame and value objects")
    parser.add_argument("--scene", help="Expected name of the default CAN3 scene")
    parser.add_argument("--motion3", help="SDK motion file to compare with the default CAN3 scene")
    parser.add_argument("--mcp", action="store_true")
    args = parser.parse_args()
    if args.mcp:
        run_mcp()
        return 0
    if not args.cmo3_path or not args.can3_path:
        parser.error("provide the CMO3/CAN3 pair or --mcp")
    try:
        keys = [ExpectedKey(**key) for key in args.keys] if args.keys is not None else None
    except TypeError:
        parser.error("--keys requires a list of parameter, frame and value objects")
    result = verify_export(args.cmo3_path, args.can3_path, keys,
                           expected_default_scene=args.scene, motion3_path=args.motion3)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
