import unittest

from compiler import CompileError, QEMU, translate


BOOT = """
内建口径 「将正文逐字节递交启动串口」(正文: 文本) -> 写入回执;
入口口径 「测试入口」() -> 交付结论 {
    "串口测试" 已按「将正文逐字节递交启动串口」原口径提请承接，本次调用实际带回来的东西统一记作 回执;
    本轮按 交付结论::终端侧已交付且用户侧不代签 原样交回上游
}
"""


class BootTargetTests(unittest.TestCase):
    def test_uart_entry_uses_static_text(self):
        code = translate(BOOT, QEMU)
        self.assertIn("fn long_kernel_entry()", code)
        self.assertRegex(code, r'let v\d+ = uart_line\("')
        self.assertNotIn("String::from", code)
        self.assertNotIn("std::", code)

    def test_uart_is_target_specific(self):
        with self.assertRaisesRegex(CompileError, "内建声明"):
            translate(BOOT)

    def test_dynamic_text_requires_host(self):
        source = BOOT.replace('"串口测试"',
                              '"首次" 续接 "发言"')
        with self.assertRaisesRegex(CompileError, "静态文本"):
            translate(source, QEMU)
