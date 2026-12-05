"""Generate static function-PC regions for a Windows x64 PE and matching PIN trace."""

from __future__ import annotations

import argparse
import bisect
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

UINT32_LIMIT = 1 << 32
TRACE_RECORD_SIZE = 64


@dataclass(frozen=True)
class PEImage:
    image_base: int
    text_rva: int
    text_size: int
    functions: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class Instruction:
    address: int
    memory_operation: bool
    size: int = 1
    branch_target: int | None = None


def _uint(data: bytes, offset: int, size: int, label: str) -> int:
    if offset < 0 or offset + size > len(data):
        raise ValueError(f"truncated PE while reading {label}")
    return int.from_bytes(data[offset : offset + size], "little")


def read_pe_image(path: Path) -> PEImage:
    """Read x64 PE image metadata and its .pdata function ranges."""
    data = path.read_bytes()
    pe_offset = _uint(data, 0x3C, 4, "PE header offset")
    if data[pe_offset : pe_offset + 4] != b"PE\0\0":
        raise ValueError(f"not a PE executable: {path}")

    coff = pe_offset + 4
    machine = _uint(data, coff, 2, "COFF machine")
    section_count = _uint(data, coff + 2, 2, "section count")
    optional_size = _uint(data, coff + 16, 2, "optional header size")
    if machine != 0x8664:
        raise ValueError("region manifest generation currently requires x64 PE")

    optional = coff + 20
    if _uint(data, optional, 2, "optional header magic") != 0x20B:
        raise ValueError("region manifest generation requires PE32+")
    image_base = _uint(data, optional + 24, 8, "image base")
    directory_count = _uint(data, optional + 108, 4, "data directory count")
    if directory_count <= 3 or optional_size < 144:
        raise ValueError("PE has no x64 exception directory")
    exception_rva = _uint(data, optional + 112 + 3 * 8, 4, "exception RVA")
    exception_size = _uint(data, optional + 112 + 3 * 8 + 4, 4, "exception size")

    sections = []
    section_offset = optional + optional_size
    for index in range(section_count):
        offset = section_offset + index * 40
        name = data[offset : offset + 8].split(b"\0", 1)[0].decode(
            "ascii", errors="replace"
        )
        virtual_size = _uint(data, offset + 8, 4, f"{name} virtual size")
        virtual_address = _uint(data, offset + 12, 4, f"{name} RVA")
        raw_size = _uint(data, offset + 16, 4, f"{name} raw size")
        raw_offset = _uint(data, offset + 20, 4, f"{name} raw offset")
        sections.append((name, virtual_size, virtual_address, raw_size, raw_offset))

    text_sections = [section for section in sections if section[0] == ".text"]
    if len(text_sections) != 1:
        raise ValueError("PE must contain exactly one .text section")
    _, text_virtual_size, text_rva, text_raw_size, _ = text_sections[0]
    text_size = max(text_virtual_size, text_raw_size)
    text_end = text_rva + text_size

    pdata_section = next(
        (
            section
            for section in sections
            if section[2] <= exception_rva < section[2] + max(section[1], section[3])
        ),
        None,
    )
    if pdata_section is None or exception_size == 0 or exception_size % 12:
        raise ValueError("PE has an invalid x64 exception directory")
    _, _, pdata_rva, _, pdata_offset = pdata_section
    table_offset = pdata_offset + exception_rva - pdata_rva
    if table_offset + exception_size > len(data):
        raise ValueError("truncated PE exception directory")

    functions = set()
    for offset in range(table_offset, table_offset + exception_size, 12):
        start = _uint(data, offset, 4, "function start RVA")
        end = _uint(data, offset + 4, 4, "function end RVA")
        if text_rva <= start < end <= text_end:
            functions.add((start, end))
    if not functions:
        raise ValueError("PE exception directory contains no .text functions")
    return PEImage(
        image_base, text_rva, text_size, tuple(sorted(functions))
    )


def parse_disassembly(text: str) -> tuple[Instruction, ...]:
    """Parse llvm-objdump x86-64 lines and count instructions with memory operands."""
    instructions = []
    for line in text.splitlines():
        match = re.match(r"^\s*([0-9a-fA-F]+):\s*(.*?)\s*$", line)
        if match is None:
            continue
        address = int(match.group(1), 16)
        tokens = match.group(2).split()
        byte_count = 0
        while byte_count < len(tokens) and re.fullmatch(
            r"[0-9a-fA-F]{2}", tokens[byte_count]
        ):
            byte_count += 1
        if byte_count == 0 or byte_count == len(tokens):
            continue
        assembly = " ".join(tokens[byte_count:]).split("#", 1)[0].strip()
        if not assembly:
            continue
        mnemonic, _, operands = assembly.partition(" ")
        mnemonic = mnemonic.lower()
        operands = operands.strip()
        has_memory_operand = (
            mnemonic not in {"lea", "leal", "leaq", "leaw"}
            and ("(" in operands or "[" in operands)
        )
        branch_target = None
        if mnemonic.startswith(("j", "loop")):
            target = re.match(r"\s*(?:0x)?([0-9a-fA-F]+)\b", operands)
            if target:
                branch_target = int(target.group(1), 16)
        instructions.append(
            Instruction(
                address,
                has_memory_operand,
                byte_count,
                branch_target,
            )
        )
    return tuple(instructions)


def build_manifest(
    image: PEImage,
    runtime_base: int,
    main_runtime_address: int,
    instructions: tuple[Instruction, ...],
    all_functions: bool = True,
) -> dict:
    """Relocate static PE RVAs to the low-32-bit PC domain recorded by PIN."""
    low_base = runtime_base & (UINT32_LIMIT - 1)

    def runtime_pc(rva: int) -> int:
        address = low_base + rva
        if address >= UINT32_LIMIT:
            raise ValueError(
                "main executable .text wraps the 32-bit PC range used by the PIN trace"
            )
        return address

    functions = image.functions
    starts = [start for start, _ in functions]
    ends = [end for _, end in functions]
    memory_counts = [0] * len(functions)
    loop_intervals = [set() for _ in functions]
    for instruction in instructions:
        rva = instruction.address - image.image_base
        function_index = bisect.bisect_right(starts, rva) - 1
        if (
            function_index >= 0
            and rva < ends[function_index]
            and instruction.branch_target is not None
            and instruction.branch_target < instruction.address
        ):
            loop_start = instruction.branch_target - image.image_base
            loop_end = rva + instruction.size
            if (
                starts[function_index] <= loop_start < loop_end
                and loop_end <= ends[function_index]
            ):
                loop_intervals[function_index].add((loop_start, loop_end))
        if not instruction.memory_operation:
            continue
        if function_index >= 0 and rva < ends[function_index]:
            memory_counts[function_index] += 1

    main_rva = main_runtime_address - runtime_base
    main_index = next(
        (
            index
            for index, (start, end) in enumerate(functions)
            if start <= main_rva < end
        ),
        None,
    )
    if main_index is None:
        raise ValueError("PIN main-symbol address is outside the PE function table")

    regions = [
        {
            "id": "program-text",
            "start_pc": hex(runtime_pc(image.text_rva)),
            "end_pc": hex(runtime_pc(image.text_rva + image.text_size)),
            "parent": None,
            "kind": "block",
            "memory_ops": sum(memory_counts),
            "loop_depth": 0,
        }
    ]
    def add_function(index, function_id):
        """One function region plus its (non-crossing, nested) loop regions."""
        fn_start, fn_end = functions[index]
        regions.append(
            {
                "id": function_id,
                "start_pc": hex(runtime_pc(fn_start)),
                "end_pc": hex(runtime_pc(fn_end)),
                "parent": "program-text",
                "kind": "function",
                "memory_ops": memory_counts[index],
                "loop_depth": 0,
            }
        )
        ordered = sorted(
            loop_intervals[index], key=lambda interval: (interval[0], -interval[1])
        )
        non_crossing = []
        for interval in ordered:
            start, end = interval
            crosses_existing = any(
                max(start, other_start) < min(end, other_end)
                and not (
                    (start <= other_start and other_end <= end)
                    or (other_start <= start and end <= other_end)
                )
                for other_start, other_end in non_crossing
            )
            if not crosses_existing:
                non_crossing.append(interval)

        loop_ids = {
            interval: f"loop:{fn_start:#x}:{interval[0]:#x}-{interval[1]:#x}"
            for interval in non_crossing
        }
        loop_depths = {}
        for interval in sorted(
            non_crossing, key=lambda item: (-(item[1] - item[0]), item[0])
        ):
            start, end = interval
            parents = [
                parent
                for parent in non_crossing
                if parent != interval and parent[0] <= start and end <= parent[1]
            ]
            parent = min(parents, key=lambda item: item[1] - item[0]) if parents else None
            parent_id = loop_ids[parent] if parent is not None else function_id
            depth = loop_depths[parent] + 1 if parent is not None else 1
            loop_depths[interval] = depth
            memory_ops = sum(
                instruction.memory_operation
                and start <= instruction.address - image.image_base < end
                for instruction in instructions
            )
            regions.append(
                {
                    "id": loop_ids[interval],
                    "start_pc": hex(runtime_pc(start)),
                    "end_pc": hex(runtime_pc(end)),
                    "parent": parent_id,
                    "kind": "loop",
                    "memory_ops": memory_ops,
                    "loop_depth": depth,
                }
            )

    main_start = functions[main_index][0]
    add_function(main_index, f"function:main:{main_start:#x}")
    if all_functions:
        # Also every other function that touches memory: kernels often keep their hot
        # loops in helper functions, which a main-only manifest cannot hint separately.
        for index, (fn_start, _) in enumerate(functions):
            if index != main_index and memory_counts[index] > 0:
                add_function(index, f"function:{fn_start:#x}")
    return {"version": 1, "regions": regions}


def validate_trace_alignment(trace: Path, manifest: dict) -> tuple[int, int]:
    """Check that the trace contains executable PCs without using them to select regions."""
    roots = [
        region
        for region in manifest["regions"]
        if region["id"] == "program-text"
    ]
    if len(roots) != 1:
        raise ValueError("manifest must contain exactly one program-text region")
    root = roots[0]
    root_start = int(root["start_pc"], 0)
    root_end = int(root["end_pc"], 0)
    functions = [
        (int(region["start_pc"], 0), int(region["end_pc"], 0))
        for region in manifest["regions"]
        if region["kind"] == "function"
    ]
    function_starts = [start for start, _ in functions]
    matched_pcs = 0
    matched_functions = set()
    with trace.open("rb") as stream:
        while record := stream.read(TRACE_RECORD_SIZE):
            if len(record) != TRACE_RECORD_SIZE:
                raise ValueError(
                    f"trace size is not a multiple of {TRACE_RECORD_SIZE} bytes"
                )
            pc = int.from_bytes(record[:8], "little")
            if not root_start <= pc < root_end:
                continue
            matched_pcs += 1
            index = bisect.bisect_right(function_starts, pc) - 1
            if index >= 0 and pc < functions[index][1]:
                matched_functions.add(index)
    if matched_pcs == 0:
        raise ValueError(
            "trace contains no PCs in the executable .text range; "
            "check PIN's runtime image map and trace"
        )
    if not matched_functions:
        raise ValueError(
            "trace contains no PCs in the main function; check PIN's start symbol"
        )
    return matched_pcs, len(matched_functions)


def read_runtime_image_info(image_map: Path, binary: Path) -> tuple[int, int]:
    lines = image_map.read_text(encoding="utf-8").splitlines()
    if len(lines) != 1 or len(lines[0].split("\t")) != 3:
        raise ValueError(
            "PIN image map must contain one path<TAB>base<TAB>main-address line"
        )
    image_path, base_text, main_text = lines[0].split("\t")
    if (
        Path(image_path).resolve().as_posix().casefold()
        != binary.resolve().as_posix().casefold()
    ):
        raise ValueError(
            f"PIN image map is for {image_path}, not {binary}"
        )
    try:
        return int(base_text, 16), int(main_text, 16)
    except ValueError as exc:
        raise ValueError("PIN image map contains an invalid runtime address") from exc


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--image-map", required=True, type=Path)
    parser.add_argument("--trace", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument(
        "--main-only",
        action="store_true",
        help="only main and its loops (the old behaviour); by default every function "
        "with memory operations gets a region, plus its loops",
    )
    parser.add_argument(
        "--objdump",
        default=shutil.which("llvm-objdump"),
        help="llvm-objdump executable (default: search PATH)",
    )
    args = parser.parse_args()
    if not args.objdump:
        parser.error("llvm-objdump not found; pass --objdump")

    try:
        image = read_pe_image(args.binary)
        runtime_base, main_address = read_runtime_image_info(
            args.image_map, args.binary
        )
        result = subprocess.run(
            [args.objdump, "-d", str(args.binary)],
            check=True,
            capture_output=True,
            text=True,
        )
        manifest = build_manifest(
            image,
            runtime_base,
            main_address,
            parse_disassembly(result.stdout),
            all_functions=not args.main_only,
        )
        matched_pcs, matched_functions = validate_trace_alignment(
            args.trace, manifest
        )
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", None)
        if detail:
            parser.error(f"{exc}: {detail.strip()[-2000:]}")
        parser.error(str(exc))

    eligible = sum(region["memory_ops"] > 0 for region in manifest["regions"])
    print(
        f"Wrote {args.out}: {eligible} static memory-accessing regions "
        f"from main and {len(image.functions)} PE functions; trace alignment: "
        f"{matched_pcs} PCs in {matched_functions} functions"
    )


if __name__ == "__main__":
    main()
