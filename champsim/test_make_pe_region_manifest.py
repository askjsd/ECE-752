import struct
import tempfile
import unittest
from pathlib import Path

from make_pe_region_manifest import (
    Instruction,
    PEImage,
    build_manifest,
    parse_disassembly,
    read_runtime_image_info,
    validate_trace_alignment,
)


class PERegionManifestTests(unittest.TestCase):
    def test_disassembly_counts_loads_and_stores_but_not_lea(self):
        text = """
140001000: 48 8b 03                   movq    (%rbx), %rax
140001003: 48 8d 43 08                leaq    8(%rbx), %rax
140001007: 48 89 43 08                movq    %rax, 8(%rbx)
14000100b: 48 83 c0 01                addq    $0x1, %rax
"""
        self.assertEqual(
            parse_disassembly(text),
            (
                Instruction(0x140001000, True, 3),
                Instruction(0x140001003, False, 4),
                Instruction(0x140001007, True, 4),
                Instruction(0x14000100B, False, 4),
            ),
        )

    def test_disassembly_extracts_direct_backward_branches(self):
        instruction = parse_disassembly(
            "140001081: 75 bd jne 0x140001040 <.text+0x40>"
        )[0]
        self.assertEqual(instruction.branch_target, 0x140001040)

    def test_manifest_relocates_ranges_to_trace_pc_domain(self):
        image = PEImage(
            image_base=0x140000000,
            text_rva=0x1000,
            text_size=0x1000,
            functions=((0x1100, 0x1200), (0x1300, 0x1380)),
        )
        manifest = build_manifest(
            image,
            runtime_base=0x181D70000,
            main_runtime_address=0x181D71300,
            instructions=(
                Instruction(0x140001100, True),
                Instruction(0x140001101, False),
                Instruction(0x140001300, True),
                Instruction(0x140001301, True),
            ),
            all_functions=False,
        )
        root, main = manifest["regions"]
        self.assertEqual((root["start_pc"], root["end_pc"]), ("0x81d71000", "0x81d72000"))
        self.assertEqual((main["start_pc"], main["end_pc"]), ("0x81d71300", "0x81d71380"))
        self.assertEqual(root["memory_ops"], 3)
        self.assertEqual(main["memory_ops"], 2)

    def test_manifest_includes_other_memory_functions_by_default(self):
        image = PEImage(
            image_base=0x140000000,
            text_rva=0x1000,
            text_size=0x1000,
            functions=((0x1100, 0x1200), (0x1300, 0x1380), (0x1400, 0x1410)),
        )
        manifest = build_manifest(
            image,
            runtime_base=0x181D70000,
            main_runtime_address=0x181D71300,
            instructions=(
                Instruction(0x140001100, True),   # helper function with a load
                Instruction(0x140001300, True),   # main
                Instruction(0x140001400, False),  # function with no memory ops
            ),
        )
        ids = [region["id"] for region in manifest["regions"]]
        self.assertEqual(
            ids, ["program-text", "function:main:0x1300", "function:0x1100"]
        )
        helper = manifest["regions"][2]
        self.assertEqual(helper["parent"], "program-text")
        self.assertEqual((helper["start_pc"], helper["end_pc"]), ("0x81d71100", "0x81d71200"))

    def test_manifest_builds_nested_static_loop_regions(self):
        image = PEImage(
            image_base=0x140000000,
            text_rva=0x1000,
            text_size=0x1000,
            functions=((0x1100, 0x1200),),
        )
        manifest = build_manifest(
            image,
            runtime_base=0x181D70000,
            main_runtime_address=0x181D71100,
            instructions=(
                Instruction(0x140001125, True),
                Instruction(0x140001135, True),
                Instruction(0x140001140, False, 2, 0x140001120),
                Instruction(0x140001150, False, 2, 0x140001100),
            ),
        )
        loops = [region for region in manifest["regions"] if region["kind"] == "loop"]
        self.assertEqual(len(loops), 2)
        inner = next(region for region in loops if region["loop_depth"] == 2)
        outer = next(region for region in loops if region["loop_depth"] == 1)
        self.assertEqual(inner["parent"], outer["id"])
        self.assertEqual(inner["memory_ops"], 2)

    def test_manifest_rejects_pc_wraparound(self):
        image = PEImage(
            image_base=0x140000000,
            text_rva=0x1000,
            text_size=0x2000,
            functions=((0x1100, 0x1200),),
        )
        with self.assertRaisesRegex(ValueError, "wraps the 32-bit PC range"):
            build_manifest(image, 0xFFFFF000, 0x100000100, ())

    def test_trace_alignment_checks_addresses_without_selecting_regions(self):
        image = PEImage(
            image_base=0x140000000,
            text_rva=0x1000,
            text_size=0x1000,
            functions=((0x1100, 0x1200),),
        )
        manifest = build_manifest(
            image,
            runtime_base=0x181D70000,
            main_runtime_address=0x181D71100,
            instructions=(Instruction(0x140001100, True),),
        )
        with tempfile.TemporaryDirectory() as directory:
            trace = Path(directory) / "sample.champsimtrace"
            trace.write_bytes(
                struct.pack("<Q", 0x81D71110) + bytes(56)
            )
            self.assertEqual(validate_trace_alignment(trace, manifest), (1, 1))

            trace.write_bytes(struct.pack("<Q", 0) + bytes(56))
            with self.assertRaisesRegex(
                ValueError, "no PCs in the executable .text range"
            ):
                validate_trace_alignment(trace, manifest)

    def test_reads_runtime_base_and_main_address_from_image_map(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "kernel.exe"
            binary.touch()
            image_map = Path(directory) / "kernel.image-map.txt"
            image_map.write_text(
                f"{binary}\t0x7ff7d6cb0000\t0x7ff7d6cb1000\n",
                encoding="utf-8",
            )
            self.assertEqual(
                read_runtime_image_info(image_map, binary),
                (0x7FF7D6CB0000, 0x7FF7D6CB1000),
            )


if __name__ == "__main__":
    unittest.main()
