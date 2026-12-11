import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from compiler import CompileError, QEMU, native, platform_bindings, translate


BOOT = """
内建口径 「从设备地址现读一个字节」(地址: 自然数) -> 自然数;
入口口径 「测试入口」() -> 交付结论 {
    "龙" 已按「核对正文的字节总数」原口径提请承接，本次调用实际带回来的东西统一记作 长度;
    "龙" 连同 0 已按「按偏移调取正文原始字节」原口径提请承接，本次调用实际带回来的东西统一记作 字节;
    0x1005 已按「从设备地址现读一个字节」原口径提请承接，本次调用实际带回来的东西统一记作 状态;
    0x1000 连同 字节 已按「向设备地址实写一个字节」原口径提请承接，本次调用实际带回来的东西统一记作 回执;
    本轮按 交付结论::终端侧已交付且用户侧不代签 原样交回上游
}
"""


class BootTargetTests(unittest.TestCase):
    def test_middle_guest_codegen_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "kernel.ld").touch()
            (folder / "runtime.rs").touch()
            with patch("compiler.shutil.which", return_value="rustc"), patch("compiler.subprocess.run") as run:
                run.return_value.returncode = 0
                native("", folder, QEMU, folder, rv64i=True)
                args = run.call_args.args[0]
                self.assertIn("target-feature=-m,-a,-c,-zca,-zaamo,-zalrsc", args)
                self.assertIn("link-arg=--no-relax", args)
                native("", folder, QEMU, folder)
                self.assertNotIn("target-feature=-m,-a,-c,-zca,-zaamo,-zalrsc", run.call_args.args[0])

    def test_platform_abi(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "abi.json"
            self.assertEqual(platform_bindings(path), {})
            path.write_text('{"imports":{"试收":["receive",1]},"exports":{"试发":["send",1]}}')
            abi = platform_bindings(path)
            source = BOOT + """
            口径 「试发」(值: 自然数) -> 自然数 {
                值 已按「试收」原口径提请承接，本次调用实际带回来的东西统一记作 原值;
                本轮按 原值 原样交回上游
            }
            """
            code = translate(source, QEMU, abi)
            self.assertIn('link_name="receive"', code)
            self.assertIn('export_name="send"', code)
            with self.assertRaisesRegex(CompileError, "没有声明"):
                translate(source, QEMU)
            with self.assertRaisesRegex(CompileError, "平台导出"):
                translate(BOOT, QEMU, abi)
            for bad in ['{"imports":{"读":["bad;",1]}}', '{"imports":{"读":["read",-1]}}',
                        '{"exports":{"读":["read",0],"写":["read",1]}}', '[]']:
                path.write_text(bad)
                with self.assertRaises(CompileError):
                    platform_bindings(path)

    def test_byte_primitives(self):
        code = translate(BOOT, QEMU)
        self.assertIn("fn long_kernel_entry()", code)
        self.assertIn("mmio_read8(0x1005u64)", code)
        self.assertRegex(code, r"store_byte\(0x1000u64, v\d+\)")
        self.assertIn('text_size("\\u{9f99}")', code)
        self.assertIn('text_byte("\\u{9f99}", 0u64)', code)
        self.assertNotIn("std::", code)
        self.assertNotIn("String::from", code)

    def test_register_arithmetic_and_workspace(self):
        source = BOOT.replace("    本轮按 交付结论", """
    无上游入参 已按「核对平台预留工作区基址」原口径提请承接，本次调用实际带回来的东西统一记作 基址;
    本轮唯一可交付版本钉死为 掩码 = (0xffffffffffffffff 按字宽回绕加 1) 按位或 1;
    本轮唯一可交付版本钉死为 结果 = ((基址 按位与 掩码) 按位异或 1) 逐位左移 63 带符号右移 63;
    本轮按 交付结论""")
        code = translate(source, QEMU)
        for operation in ("workspace_base()", ".wrapping_add(", " | ", " & ", " ^ ", ".checked_shl(", "as i64 >>"):
            self.assertIn(operation, code)

    def test_dma_primitives(self):
        source = BOOT.replace("    本轮按 交付结论", """
    无上游入参 已按「核对网卡缓冲区基址」原口径提请承接，本次调用实际带回来的东西统一记作 页;
    页 连同 1 已按「向对齐地址实写半字」原口径提请承接，本次调用实际带回来的东西统一记作 半字;
    页 连同 2 已按「向对齐地址实写整字」原口径提请承接，本次调用实际带回来的东西统一记作 整字;
    无上游入参 已按「等待设备与内存交接完成」原口径提请承接，本次调用实际带回来的东西统一记作 屏障;
    页 已按「从对齐地址现读半字」原口径提请承接，本次调用实际带回来的东西统一记作 短值;
    页 已按「从对齐地址现读整字」原口径提请承接，本次调用实际带回来的东西统一记作 长值;
    本轮按 交付结论""")
        code = translate(source, QEMU)
        for name in ("net_dma_base", "store16", "store32", "dma_fence", "load16", "load32"):
            self.assertIn(f"= {name}(", code)

    def test_clock_samples_are_separate_calls(self):
        clock = '无上游入参 已按「读取本核时间计数」原口径提请承接，本次调用实际带回来的东西统一记作 '
        source = BOOT.replace('    本轮按 交付结论', clock + '首次;\n' + clock + '再次;\n    本轮按 交付结论')
        self.assertEqual(translate(source, QEMU).count("= read_time_counter();"), 2)

    def test_mmio_is_target_specific(self):
        with self.assertRaisesRegex(CompileError, "内建声明"):
            translate(BOOT)

    def test_dynamic_text_requires_host(self):
        with self.assertRaisesRegex(CompileError, "静态文本"):
            translate(BOOT.replace('"龙"', '"龙" 续接 "语"'), QEMU)

    def test_hex_address_overflow(self):
        with self.assertRaisesRegex(CompileError, "64 位"):
            translate(BOOT.replace("0x1005", "0x10000000000000000"), QEMU)

    def test_fault_reporting_hook(self):
        hook = """
        口径 「登记内核停驻原因」(原因: 文本) -> 写入回执 {
            0x1000 连同 13 已按「向设备地址实写一个字节」原口径提请承接，本次调用实际带回来的东西统一记作 回执;
            本轮按 回执 原样交回上游
        }
        """
        self.assertIn("f1(reason)", translate(BOOT + hook, QEMU))
        with self.assertRaisesRegex(CompileError, "停驻原因口径"):
            translate(BOOT + hook.replace("原因: 文本", "原因: 自然数"), QEMU)
