import os
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

if sys.platform.startswith("linux"):
    import fcntl
    import pty
    import termios

ROOT = Path(__file__).resolve().parents[1]
GAME = ROOT / "examples/tetris.long"
OK = "交付结论::终端侧已交付且用户侧不代签"
FAIL = "交付结论::写入失败"


def call(name, args, binding):
    return f"{' 连同 '.join(args)} 已按「{name}」原口径提请承接，本次调用实际带回来的东西统一记作 {binding};"


def require(expr):
    return f"需要注意的是，已坐实 不代表 ({expr}) {{ 本轮按 {FAIL} 原样交回上游 }}"


class Session:
    def __init__(self, binary):
        self.master, self.slave = pty.openpty()
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        self.original = termios.tcgetattr(self.slave)
        self.child = subprocess.Popen([binary], stdin=self.slave, stdout=self.slave, stderr=self.slave)
        self.buffer = b""

    def through(self, end, timeout=3):
        deadline = time.monotonic() + timeout
        while end not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.master], [], [], remaining)[0]:
                raise AssertionError(f"missing {end!r}; output tail: {self.buffer[-180:]!r}")
            self.buffer += os.read(self.master, 16384)
        n = self.buffer.index(end) + len(end)
        chunk, self.buffer = self.buffer[:n], self.buffer[n:]
        return chunk

    def frame(self, keys=b""):
        if keys:
            os.write(self.master, keys)
        return self.through("╰────────────────────╯\x1b[K".encode()).decode()

    def close(self):
        if self.child.poll() is None:
            self.child.kill()
        self.child.wait()
        os.close(self.master)
        os.close(self.slave)


def blocks(frame):
    cells = set()
    for y, row in enumerate(re.findall("│(.*?)│", frame)):
        x = 0
        for token in re.findall(r"\x1b\[48;5;\d+m  \x1b\[0m|\x1b\[38;5;245m··\x1b\[0m|  ", row):
            if token.startswith("\x1b[48"):
                cells.add((x, y))
            x += 1
    return cells


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("stty") and shutil.which("rustc"),
                     "interactive tests require Linux, stty and rustc")
class TetrisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.binary = Path(cls.tmp.name) / "tetris"
        subprocess.run([ROOT / "long_bin", "build", GAME, "-o", cls.binary], check=True)

    def session(self):
        session = Session(self.binary)
        self.addCleanup(session.close)
        return session

    def test_play_and_restore(self):
        game = self.session()
        first = blocks(game.frame())
        self.assertEqual(len(first), 4)
        self.assertEqual(blocks(game.frame(b"\x1b[D")), {(x-1, y) for x, y in first})
        self.assertEqual(blocks(game.frame(b"d")), first)
        self.assertEqual(blocks(game.frame(b"s")), {(x, y+1) for x, y in first})
        self.assertEqual(blocks(game.frame()), {(x, y+2) for x, y in first})
        self.assertEqual(len(blocks(game.frame(b"\x1b[A"))), 4)
        paused = game.frame(b"p")
        self.assertIn("下落义务暂缓履行，", paused)
        self.assertIn("悬空不代表通过验收。", paused)
        os.write(game.master, b" ")
        self.assertFalse(select.select([game.master], [], [], 0.75)[0])
        self.assertIn("运行中", game.frame(b"p"))
        landed = game.frame(b" ")
        self.assertGreater(len(blocks(landed)), 4)
        self.assertRegex(landed, r"得分  [1-9]")
        for _ in range(24):
            frame = game.frame(b" ")
            if "本单已满" in frame:
                self.assertIn("下一件已抵达交付现场，", frame)
                self.assertIn("到场不等于准予入场。", frame)
                break
        else:
            self.fail("central stack did not top out")
        restarted = game.frame(b"r")
        self.assertIn("运行中", restarted)
        self.assertIn("得分  0", restarted)
        self.assertEqual(len(blocks(restarted)), 4)
        os.write(game.master, b"q")
        self.assertEqual(game.child.wait(timeout=3), 0)
        self.assertIn(b"\x1b[?25h", game.through(b"\x1b[?1049l"))
        self.assertEqual(termios.tcgetattr(game.slave), game.original)

    def test_clear_notice_on_hard_drop(self):
        # Leave a horizontal I-shaped gap in the bottom row.
        seed = [call("按位更新台账并交回实值", ["底账", str(i), "7"], f"预置{i}")
                for i in (190, 191, 192, 197, 198, 199)]
        fixture = GAME.read_text().replace("本轮允许滚动复核的是 色号 = 首件;",
            "\n".join(seed + ["本轮允许滚动复核的是 色号 = 1;"]))
        src = Path(self.tmp.name) / "预置棋盘.long"
        binary = src.with_suffix("")
        src.write_text(fixture)
        subprocess.run([ROOT / "long_bin", "build", src, "-o", binary], check=True)
        game = Session(binary)
        self.addCleanup(game.close)
        self.assertNotIn("销账", game.frame())
        clear = game.frame(b" ")
        self.assertIn("消行  1", clear)
        self.assertIn("这一行手续齐了，", clear)
        self.assertIn("准予原地销账。", clear)
        self.assertNotIn("销账", game.frame(b"p"))
        self.assertIn("准予原地销账。", game.frame(b"p"))
        deadline = time.monotonic() + 6
        while "销账" in game.frame():
            self.assertLess(time.monotonic(), deadline)
        self.assertNotIn("销账", game.frame(b"r"))

    def test_multiple_clear_notices(self):
        for count, first, second in [
            (2, "两行合并销账，", "空位由空气代持。"),
            (3, "三层楼板已撤编，", "楼上按原门牌下沉履职。"),
            (4, "四层实体已追认为空气，", "空气因占满四行一并核销。"),
        ]:
            with self.subTest(count=count):
                seed = [call("按位更新台账并交回实值", ["底账", str(i), "7"], f"预置{i}")
                        for i in range(200 - 10 * count, 200) if i % 10 != 5]
                fixture = GAME.read_text().replace("本轮允许滚动复核的是 色号 = 首件;",
                    "\n".join(seed + ["本轮允许滚动复核的是 色号 = 1;"]))
                src = Path(self.tmp.name) / "多行验收.long"
                src.write_text(fixture)
                binary = src.with_suffix("")
                subprocess.run([ROOT / "long_bin", "build", src, "-o", binary], check=True)
                game = Session(binary)
                try:
                    game.frame()
                    game.frame(b"w")
                    result = game.frame(b" ")
                    self.assertIn(f"消行  {count}", result)
                    self.assertIn(first, result)
                    self.assertIn(second, result)
                finally:
                    game.close()

    def test_interrupt_and_redirected_input(self):
        result = subprocess.run([self.binary], stdin=subprocess.DEVNULL, capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn(b"\x1b", result.stdout)
        for key in (b"\x03", None):
            game = self.session()
            game.frame()
            if key:
                os.write(game.master, key)
            else:
                game.child.send_signal(signal.SIGTERM)
            game.child.wait(timeout=3)
            self.assertEqual(termios.tcgetattr(game.slave), game.original)

    def test_four_lines_collision_rotation_and_bag(self):
        body = [call("新开等长空白台账", ["200"], "账")]
        def add(name, args, result):
            body.append(call(name, args, result))
        for i in list(range(160, 200)) + [150]:
            add("按位更新台账并交回实值", ["账", str(i), "7"], f"初值{i}")
        add("满行先行核销，其余各行按原顺序回填", ["账"], "核销")
        body.append(require("核销 对齐到 4"))
        add("按位调取已登记数值", ["账", "190"], "残存")
        add("按位调取已登记数值", ["账", "150"], "旧位")
        body.append(require("残存 对齐到 7 且 旧位 对齐到 0"))
        add("按本次同时核销的行数兑现分值", ["4", "2"], "分")
        body.append(require("分 对齐到 1600"))
        shape = "按来件方向核对四格占用底稿"
        fits = "只认四格都能落位的实证"
        add(shape, ["1", "0"], "横条")
        add(fits, ["账", "横条", "2", "0"], "碰壁")
        add(fits, ["账", "横条", "3", "18"], "压住旧格")
        body.append(require("已坐实 不等于 (碰壁 或 压住旧格)"))
        add(shape, ["1", "1"], "竖条")
        add("先核旋转后的空位，再谈横向让位", ["账", "横条", "1", "0"], "让位列")
        body.append(require("让位列 对齐到 3"))
        for piece in range(1, 8):
            for r in range(4):
                name = f"底稿{piece}号{r}向"
                add(shape, [str(piece), str(r)], name)
                add("终端输出", [name], "示数"+name)
        add("新开等长空白台账", ["7"], "袋")
        add("七件齐套以后再重排交付次序", ["袋"], "已洗牌")
        for i in range(7):
            add("按位调取已登记数值", ["袋", str(i)], f"件{i}")
            add("终端输出", [f"件{i}"], f"袋项{i}")
        program = GAME.read_text().split("入口口径")[0] + "入口口径 「验收」() -> 交付结论 {\n"
        program += "\n".join(body) + f"\n本轮按 {OK} 原样交回上游\n}}"
        path = Path(self.tmp.name) / "验收.long"
        path.write_text(program)
        result = subprocess.run([ROOT / "long_bin", "run", path], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = list(map(int, result.stdout.splitlines()))
        for mask in data[:28]:
            self.assertEqual(mask.bit_count(), 4)
            self.assertLess(mask, 65536)
        self.assertEqual(sorted(data[28:]), list(range(1, 8)))
