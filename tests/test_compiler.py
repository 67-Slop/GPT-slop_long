import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from compiler import CompileError, translate

HELLO = (ROOT / "examples/hello.long").read_text()
FACTORIAL = (ROOT / "examples/factorial.long").read_text()
OK = "本轮按 交付结论::终端侧已交付且用户侧不代签 原样交回上游"
FAIL = "本轮按 交付结论::写入失败 原样交回上游"


def entry(body):
    return "入口口径 「验收」() -> 交付结论 {\n" + body + "\n}"


class CompilerTests(unittest.TestCase):
    def test_diagnostics(self):
        fixtures = [
            (entry("需要注意的是，1 {" + OK + "}"), "需要判定"),
            (entry("需要注意的是，已坐实 {" + OK + "}"), "未交付返回值"),
            (entry(OK + "\n" + FAIL), "没有可达路径"),
            (entry("本轮按 未登记 原样交回上游"), "当前作用域"),
            (entry("本轮按 1 原样交回上游"), "需要交付结论"),
            (entry("需要注意的是，已坐实 { 本轮唯一可交付版本钉死为 甲 = 1; } 本轮按 甲 原样交回上游"), "当前作用域"),
            (entry("需要注意的是，已坐实 不代表 1 {" + OK + "}" + FAIL), "需要判定"),
            (HELLO.replace("剩下的情况兜到这里", "调用已经走完"), "证据组合没有归属"),
            (HELLO.replace("可交付正文", "判定"), "需要 '可交付正文'"),
            (HELLO.replace('"HelloWorld"', '"bad\\q"'), "Unicode 字符串"),
            (FACTORIAL.replace("往下回撤 1", "往下回撤 18446744073709551616"), "64 位"),
            (FACTORIAL.replace("5 已按", '"五" 已按'), "需要自然数"),
            (FACTORIAL.replace("5 已按", "5 连同 2 已按"), "需要 1 项入参"),
        ]
        for source, reason in fixtures:
            with self.subTest(reason=reason), self.assertRaisesRegex(CompileError, reason):
                translate(source)

    def test_interactive_language_contracts(self):
        translate("内建口径 「接管本次交互终端」() -> 判定;" + entry(OK))
        for source, reason in [
            ("本轮唯一可交付版本钉死为 值 = 0; 将本轮口径更新为 值 = 1;", "可变|滚动复核"),
            ('本轮允许滚动复核的是 值 = 0; 将本轮口径更新为 值 = "零";', "需要自然数"),
            ("只要下列依据仍然成立，3 {}", "需要判定"),
        ]:
            with self.subTest(source=source), self.assertRaisesRegex(CompileError, reason):
                translate(entry(source + OK))

    def test_error_location(self):
        with self.assertRaisesRegex(CompileError, r"^2:4:"):
            translate(entry("   未绑定 已按「未知」"))

    def test_forward_and_multi_argument_call(self):
        translate(entry("1 连同 2 已按「归总」原口径提请承接，本次调用实际带回来的东西统一记作 总量;\n" + OK)
                  + "口径 「归总」(甲: 自然数, 乙: 自然数) -> 自然数 { 本轮按 甲 往上追加 乙 原样交回上游 }")


@unittest.skipUnless(shutil.which("rustc"), "native tests require rustc")
class NativeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def invoke(self, action, source, *args, stdout=subprocess.PIPE):
        path = self.tmp / "验收样例.long"
        path.write_text(source)
        return subprocess.run([ROOT / "long_bin", action, path, *args], stdout=stdout, stderr=subprocess.PIPE)

    def test_build_and_failed_build_preserves_binary(self):
        output = self.tmp / "独立产物"
        result = self.invoke("build", HELLO, "-o", output)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = output.read_bytes()
        self.assertEqual(self.invoke("build", entry(""), "-o", output).returncode, 2)
        self.assertEqual(output.read_bytes(), data)
        ran = subprocess.run([output], capture_output=True, cwd=self.tmp)
        self.assertEqual((ran.returncode, ran.stdout, ran.stderr), (0, b"HelloWorld\n", b""))

    @unittest.skipUnless(Path("/dev/full").exists(), "requires /dev/full")
    def test_write_failure(self):
        with open("/dev/full", "wb") as device:
            self.assertEqual(self.invoke("run", HELLO, stdout=device).returncode, 1)

    def test_recursion_and_checked_math(self):
        for n, expected in [(0, 1), (1, 1), (5, 120), (20, 2432902008176640000)]:
            with self.subTest(n=n):
                result = self.invoke("run", FACTORIAL.replace("5 已按", f"{n} 已按"))
                self.assertEqual((result.returncode, result.stdout), (0, f"{expected}\n".encode()), result.stderr)
        result = self.invoke("run", FACTORIAL.replace("5 已按", "21 已按"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("数值已超出".encode(), result.stderr)

    def test_evidence_truth_table(self):
        for op in ("不代表", "不等于"):
            for a in ("已坐实", "尚无实据"):
                for b in ("已坐实", "尚无实据"):
                    with self.subTest(op=op, a=a, b=b):
                        src = entry(f"需要注意的是，{a} {op} {b} {{ {OK} }} 其余情形按原路径继续承接 {{ {FAIL} }}")
                        result = self.invoke("run", src)
                        expected = 0 if a == "已坐实" and b == "尚无实据" else 1
                        self.assertEqual(result.returncode, expected, result.stderr)

    def test_string_is_data(self):
        result = self.invoke("run", HELLO.replace('"HelloWorld"', '"} // 🐉 \\"{code}\\"\u0009"'.replace("\t", "\\t")))
        self.assertEqual(result.stdout, '} // 🐉 "{code}"\t\n'.encode(), result.stderr)


if __name__ == "__main__":
    unittest.main()
