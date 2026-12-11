"""Parser, type checker and native backend for GPT-slop_long."""
from __future__ import annotations

import argparse
import bisect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path


class CompileError(Exception):
    pass


@dataclass(frozen=True)
class Token:
    value: str
    line: int
    col: int
    kind: str

    def error(self, message: str) -> CompileError:
        return CompileError(f"{self.line}:{self.col}: {message}")


PATTERN = re.compile(
    r'(?P<space>\s+)|(?P<comment>//[^\n]*)|(?P<quoted>「[^「」\n]+」)|'
    r'(?P<string>"(?:[^"\\\n]|\\[^\n])*")|(?P<number>[0-9]+)|'
    r'(?P<word>[^\W\d]\w*)|(?P<punct>->|=>|::|[{}():,，;；=])|(?P<bad>.)'
)


def tokenize(source: str) -> list[Token]:
    lines = [0, *(m.end() for m in re.finditer("\n", source))]
    tokens = []
    for match in PATTERN.finditer(source):
        if match.lastgroup in {"space", "comment"}:
            continue
        line = bisect.bisect_right(lines, match.start())
        value = match.group()
        token = Token({"，": ",", "；": ";"}.get(value, value), line,
                      match.start() - lines[line - 1] + 1, match.lastgroup)
        if token.kind == "bad":
            raise token.error(f"这个字符没有对应口径：{value!r}")
        tokens.append(token)
    return tokens + [Token("<EOF>", len(lines), len(source) - lines[-1] + 1, "end")]


TYPES = {"自然数": "u64", "文本": "String", "判定": "bool", "写入回执": "Receipt", "交付结论": "Outcome"}
OUTCOMES = {
    "写入失败": "Failed", "调用已闭环但正文落点待核实": "Unknown",
    "终端侧已交付且用户侧不代签": "Written", "用户已读": "Read",
    "回执不足以支撑进一步表述": "Unknown",
}
FACTS = {
    "调用已经走完": "returned", "正文已经写进去": "written",
    "用户本人已经看见": "read", "写入侧已明确退回": "failed",
}
OUTPUT = {"终端输出", "把这句原样递到终端，落屏情况以写入侧回执为准"}
OPERATORS = {
    "不代表": (1, "判定", "判定"), "不等于": (1, "判定", "判定"),
    "且": (2, "判定", "判定"), "不超过": (3, "自然数", "判定"),
    "至少达到": (3, "自然数", "判定"), "对齐到": (3, "自然数", "判定"),
    "往下回撤": (4, "自然数", "自然数"), "往上追加": (4, "自然数", "自然数"),
    "按份归集": (5, "自然数", "自然数"),
}


class Reader:
    def __init__(self, tokens: list[Token]):
        self.tokens = tokens
        self.pos = 0

    @property
    def here(self) -> Token:
        return self.tokens[self.pos]

    def pop(self) -> Token:
        token = self.here
        if token.kind == "end":
            raise token.error("源码已到尾部，当前口径还缺少收口")
        self.pos += 1
        return token

    def take(self, value: str) -> bool:
        if self.here.value != value:
            return False
        self.pop()
        return True

    def want(self, value: str) -> None:
        if not self.take(value):
            raise self.here.error(f"此处需要 {value!r}，实际收到 {self.here.value!r}")

    def name(self, kind: str = "word") -> Token:
        if self.here.kind != kind:
            raise self.here.error("这里需要「口径名」" if kind == "quoted" else "这里需要一个名称")
        return self.pop()

    def type_name(self) -> str:
        token = self.name()
        if token.value not in TYPES:
            raise token.error(f"尚未定义类型 {token.value!r}")
        return token.value


@dataclass
class Function:
    token: Token
    symbol: str
    params: list[tuple[Token, str]]
    result: str
    body: list[Token]
    entry: bool


def declarations(tokens: list[Token]) -> dict[str, Function]:
    reader = Reader(tokens)
    functions: dict[str, Function] = {}
    entry = False
    declared_builtins: set[str] = set()
    while reader.here.kind != "end":
        if reader.take("内建口径"):
            token = reader.name("quoted")
            name = token.value[1:-1]
            if name not in OUTPUT or name in declared_builtins:
                raise token.error("当前标准库无法签收这项内建声明")
            reader.want("(")
            reader.name()
            reader.want(":")
            reader.want("可交付正文")
            reader.want(")")
            reader.want("->")
            reader.want("写入回执")
            reader.want(";")
            declared_builtins.add(name)
            continue
        is_entry = reader.take("入口口径")
        if not is_entry:
            reader.want("口径")
        token = reader.name("quoted")
        name = token.value[1:-1]
        if name in functions or name in OUTPUT:
            raise token.error("同一口径已有承接方，重复声明无法核验")
        reader.want("(")
        params = []
        if not reader.take(")"):
            while True:
                param = reader.name()
                reader.want(":")
                params.append((param, reader.type_name()))
                if reader.take(")"):
                    break
                reader.want(",")
        reader.want("->")
        result = reader.type_name()
        if is_entry:
            if entry or params or result != "交付结论":
                raise token.error("入口只接受一份声明，参数应为空，交回类型应为交付结论")
            entry = True
        reader.want("{")
        start, depth = reader.pos, 1
        while depth:
            delimiter = reader.pop().value
            depth += (delimiter == "{") - (delimiter == "}")
        functions[name] = Function(token, f"f{len(functions)}", params, result,
                                   tokens[start:reader.pos - 1] + [tokens[-1]], is_entry)
    if not entry:
        raise reader.here.error("现有材料缺少入口口径")
    return functions


@dataclass(frozen=True)
class Value:
    code: str
    type: str

    def require(self, expected: str, token: Token) -> Value:
        if self.type != expected:
            raise token.error(f"口径没有对齐：需要{expected}，实际为{self.type}")
        return self


def rust_string(token: Token) -> str:
    try:
        value = json.loads(token.value)
        value.encode("utf-8")
    except (ValueError, UnicodeError) as exc:
        raise token.error("文本未形成有效的 Unicode 字符串") from exc
    return '"' + ''.join(f"\\u{{{ord(char):x}}}" for char in value) + '"'


class Body(Reader):
    def __init__(self, fn: Function, functions: dict[str, Function]):
        super().__init__(fn.body)
        self.fn = fn
        self.functions = functions
        self.scopes: list[dict[str, Value]] = [{}]
        self.count = 0
        self.facts: list[Value] = []
        self.lines: list[str] = []

    def bind(self, token: Token, typ: str) -> str:
        if token.value in self.scopes[-1] or token.value in FACTS or token.value in {"已坐实", "尚无实据", "交付结论"}:
            raise token.error(f"{token.value!r} 已被占用")
        symbol = f"v{self.count}"
        self.count += 1
        self.scopes[-1][token.value] = Value(symbol, typ)
        return symbol

    def atom(self) -> Value:
        token = self.pop()
        word = token.value
        if token.kind == "number":
            digits = word.lstrip("0") or "0"
            if (len(digits), digits) > (20, "18446744073709551615"):
                raise token.error("字面量超出自然数的 64 位承接范围")
            return Value(digits + "u64", "自然数")
        if token.kind == "string":
            return Value(f"String::from({rust_string(token)})", "文本")
        if word == "(":
            result = self.expression()
            self.want(")")
            return result
        if word in {"已坐实", "尚无实据"}:
            return Value("true" if word == "已坐实" else "false", "判定")
        if word == "交付结论":
            self.want("::")
            variant = self.name()
            if variant.value not in OUTCOMES:
                raise variant.error("这个结论尚未登记")
            return Value("Outcome::" + OUTCOMES[variant.value], "交付结论")
        if word in FACTS:
            if not self.facts:
                raise token.error("需先指定本轮核验的写入回执")
            return Value(f"{self.facts[-1].code}.{FACTS[word]}", "判定")
        for scope in reversed(self.scopes):
            if word in scope:
                value = scope[word]
                return Value(f"{value.code}.clone()", value.type)
        raise token.error(f"没有证据表明 {word!r} 已经绑定到当前作用域")

    def expression(self, minimum: int = 1) -> Value:
        left = self.atom()
        while self.here.value in OPERATORS:
            token = self.here
            prec, operand, result = OPERATORS[token.value]
            if prec < minimum:
                break
            self.pop()
            a = left.require(operand, token).code
            b = self.expression(prec + 1).require(operand, token).code
            op = token.value
            checked = {"往下回撤": "checked_sub", "往上追加": "checked_add", "按份归集": "checked_mul"}
            if op in checked:
                code = f'({a}).{checked[op]}({b}).unwrap_or_else(|| stop({token.line}, "数值已超出自然数可交付范围"))'
            elif op in {"不代表", "不等于"}:
                code = f"({a} && !({b}))"
            else:
                symbol = {"且": "&&", "不超过": "<=", "至少达到": ">=", "对齐到": "=="}[op]
                code = f"({a} {symbol} {b})"
            left = Value(code, result)
        return left

    def declare(self, name: Token, value: Value) -> None:
        self.lines.append(f"let {self.bind(name, value.type)} = {value.code};")

    def call(self) -> None:
        args = []
        if not self.take("无上游入参"):
            args.append(self.expression())
            while self.take("连同"):
                args.append(self.expression())
        self.want("已按")
        target = self.name("quoted")
        name = target.value[1:-1]
        self.want("原口径提请承接")
        self.want(",")
        self.want("本次调用实际带回来的东西统一记作")
        binding = self.name()
        self.want(";")
        if name in OUTPUT:
            if len(args) != 1 or args[0].type not in {"文本", "自然数"}:
                raise target.error("终端输出只接收一份文本或自然数")
            value = Value(f"deliver({args[0].code})", "写入回执")
        else:
            if name not in self.functions:
                raise target.error("被提请承接的口径没有声明")
            fn = self.functions[name]
            if len(args) != len(fn.params):
                raise target.error(f"口径需要 {len(fn.params)} 项入参，实际收到 {len(args)} 项")
            codes = [arg.require(typ, target).code for arg, (_, typ) in zip(args, fn.params)]
            value = Value(f"{fn.symbol}({', '.join(codes)})", fn.result)
        self.declare(binding, value)

    def block(self) -> bool:
        self.want("{")
        self.scopes.append({})
        returns = self.statements()
        self.want("}")
        self.scopes.pop()
        return returns

    def evidence_match(self) -> bool:
        token = self.here
        receipt = self.expression().require("写入回执", token)
        self.want(",")
        self.want("完成度报到哪一层")
        self.want(",")
        self.want("取决于证据实际走到哪一层")
        self.want("{")
        self.facts.append(receipt)
        first, total = True, True
        while self.here.value != "}":
            fallback = self.take("剩下的情况兜到这里")
            if fallback:
                self.lines.append("{" if first else "else {")
            else:
                test = self.expression().require("判定", token)
                self.lines.append(f"{'if' if first else 'else if'} {test.code} {{")
            self.want("=>")
            returns = self.block()
            total = total and returns
            self.lines.append("}")
            self.take(",")
            if fallback:
                self.want("}")
                self.facts.pop()
                return total
            first = False
        raise self.here.error("尚有证据组合没有归属，请用“剩下的情况兜到这里”承接")

    def statements(self) -> bool:
        returned = False
        while self.here.kind != "end" and self.here.value != "}":
            token = self.here
            if returned:
                raise token.error("上一项已完成交割，后续语句没有可达路径")
            if self.take("本轮唯一可交付版本钉死为"):
                name = self.name()
                self.want("=")
                self.declare(name, self.expression())
                self.want(";")
            elif self.take("需要注意的是"):
                self.want(",")
                test = self.expression().require("判定", token)
                self.lines.append(f"if {test.code} {{")
                yes = self.block()
                self.lines.append("}")
                if self.take("其余情形按原路径继续承接"):
                    self.lines.append("else {")
                    no = self.block()
                    self.lines.append("}")
                    returned = yes and no
            elif self.take("关于"):
                returned = self.evidence_match()
            elif self.take("本轮按"):
                value = self.expression().require(self.fn.result, token)
                self.want("原样交回上游")
                self.take(";")
                self.lines.append(f"return {value.code};")
                returned = True
            else:
                self.call()
        return returned

    def compile(self) -> str:
        params = [f"{self.bind(token, typ)}: {TYPES[typ]}" for token, typ in self.fn.params]
        self.lines.append(f"fn {self.fn.symbol}({', '.join(params)}) -> {TYPES[self.fn.result]} {{")
        if not self.statements():
            raise self.fn.token.error("存在走到块尾仍未交付返回值的路径")
        self.lines.append("}")
        return "\n".join(self.lines)


RUNTIME = """
#![allow(dead_code, unused_variables, unused_parens)]
use std::io::{self, Write};

#[derive(Clone, Copy)]
struct Receipt { returned: bool, written: bool, failed: bool, read: bool }

fn deliver(value: impl std::fmt::Display) -> Receipt {
    let mut output = io::stdout().lock();
    let result = writeln!(output, "{value}").and_then(|_| output.flush());
    Receipt { returned: true, written: result.is_ok(), failed: result.is_err(), read: false }
}

#[derive(Clone, Copy)]
enum Outcome { Written, Read, Failed, Unknown }

fn stop(line: usize, reason: &str) -> ! {
    eprintln!("[FAILED] 第 {line} 行：{reason}");
    std::process::exit(2)
}
"""


def translate(source: str) -> str:
    functions = declarations(tokenize(source))
    chunks = [RUNTIME, *(Body(fn, functions).compile() for fn in functions.values())]
    entry = next(fn.symbol for fn in functions.values() if fn.entry)
    chunks.append(f"""fn main() {{
        let status = match {entry}() {{
            Outcome::Written | Outcome::Read => 0, Outcome::Failed => 1, Outcome::Unknown => 2
        }};
        std::process::exit(status)
    }}""")
    return "\n".join(chunks)


def native(code: str, folder: Path) -> Path:
    compiler = shutil.which("rustc")
    if compiler is None:
        raise CompileError("原生编译需要 PATH 中可用的 rustc")
    generated = folder / "program.rs"
    generated.write_text(code, encoding="utf-8")
    binary = folder / "program"
    result = subprocess.run([compiler, "--edition=2021", "-O", str(generated), "-o", str(binary)])
    if result.returncode:
        raise CompileError("原生后端未形成产物，详见 rustc 诊断")
    return binary


def main() -> int:
    parser = argparse.ArgumentParser(prog="long_bin", description="GPT-slop_long 原生编译器")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in [("check", "核验语法、类型与返回路径"), ("run", "编译并运行"), ("build", "生成本机可执行文件")]:
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("source", type=Path)
        if name == "build":
            sub.add_argument("-o", "--output", type=Path)
    args = parser.parse_args()
    source = args.source
    try:
        code = translate(source.read_text(encoding="utf-8"))
        if args.command == "check":
            return 0
        if args.command == "run":
            with tempfile.TemporaryDirectory(prefix="long-bin-") as tmp:
                return subprocess.run([native(code, Path(tmp))]).returncode
        output = args.output or source.with_suffix("")
        if output.resolve() in {source.resolve(), Path(__file__).resolve(), Path(sys.argv[0]).resolve()}:
            raise CompileError("输出路径与源码或编译器重合，请用 -o 单独指定产物")
        with tempfile.TemporaryDirectory(prefix=".long-bin-", dir=output.parent) as tmp:
            binary = native(code, Path(tmp))
            os.replace(binary, output)
        return 0
    except (CompileError, OSError, UnicodeError) as exc:
        print(f"[FAILED] {source}:{exc}", file=sys.stderr)
        return 2
    except RecursionError:
        print(f"[FAILED] {source}:源码嵌套深度超出编译器承接范围", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
