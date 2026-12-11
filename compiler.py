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
    r'(?P<string>"(?:[^"\\\n]|\\[^\n])*")|(?P<number>0[xX][0-9a-fA-F]+|[0-9]+)|'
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


TYPES = {"台账": "Ledger", "自然数": "u64", "文本": "String", "判定": "bool", "写入回执": "Receipt", "交付结论": "Outcome"}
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
# Host operations are general-purpose. Games own their board, rules and rendering.
BUILTINS = {
    "新开等长空白台账": ("new_ledger", ["自然数"], "台账"),
    "留存一份独立快照": ("copy_ledger", ["台账"], "台账"),
    "按位调取已登记数值": ("get_cell", ["台账", "自然数"], "自然数"),
    "按位更新台账并交回实值": ("set_cell", ["台账", "自然数", "自然数"], "自然数"),
    "将账面数值转成可见正文": ("number_text", ["自然数"], "文本"),
    "在上限之内抽取一个序号": ("sample", ["自然数"], "自然数"),
    "接管本次交互终端": ("term_open", [], "判定"),
    "限时等候下一份按键回执": ("term_key", ["自然数"], "自然数"),
    "调取单调时钟毫秒读数": ("elapsed_ms", [], "自然数"),
    "将整帧正文同步到终端": ("term_frame", ["文本"], "判定"),
}
HOST_BUILTINS = {**BUILTINS, **{name: ("deliver", ["可交付正文"], "写入回执") for name in OUTPUT}}
QEMU = "qemu-rv64"
QEMU_TRIPLE = "riscv64imac-unknown-none-elf"
QEMU_BUILTINS = {
    "核对客机可用字节数": ("guest_ram_size", [], "自然数"),
    "按开机底稿复位客机": ("reset_guest", [], "自然数"),
    "核对平台预留工作区基址": ("workspace_base", [], "自然数"),
    "核对网卡缓冲区基址": ("net_dma_base", [], "自然数"),
    "等待设备与内存交接完成": ("dma_fence", [], "自然数"),
    "从对齐地址现读半字": ("load16", ["自然数"], "自然数"),
    "向对齐地址实写半字": ("store16", ["自然数", "自然数"], "自然数"),
    "从对齐地址现读整字": ("load32", ["自然数"], "自然数"),
    "向对齐地址实写整字": ("store32", ["自然数", "自然数"], "自然数"),
    "读取本核时间计数": ("read_time_counter", [], "自然数"),
    "从设备地址现读一个字节": ("mmio_read8", ["自然数"], "自然数"),
    "向设备地址实写一个字节": ("store_byte", ["自然数", "自然数"], "写入回执"),
    "核对正文的字节总数": ("text_size", ["文本"], "自然数"),
    "按偏移调取正文原始字节": ("text_byte", ["文本", "自然数"], "自然数"),
}
OPERATORS = {
    "按字宽回绕加": (4, "自然数", "自然数"),
    "按位与": (4, "自然数", "自然数"), "按位或": (4, "自然数", "自然数"),
    "按位异或": (4, "自然数", "自然数"), "逐位左移": (5, "自然数", "自然数"),
    "带符号右移": (5, "自然数", "自然数"),
    "不代表": (1, "判定", "判定"), "不等于": (1, "判定", "判定"),
    "或": (1, "判定", "判定"), "续接": (4, "文本", "文本"),
    "取整商": (5, "自然数", "自然数"), "留取余量": (5, "自然数", "自然数"),
    "逐位右移": (5, "自然数", "自然数"),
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


def declarations(tokens: list[Token], builtins: dict = HOST_BUILTINS) -> dict[str, Function]:
    reader = Reader(tokens)
    functions: dict[str, Function] = {}
    entry = False
    declared_builtins: set[str] = set()
    while reader.here.kind != "end":
        if reader.take("内建口径"):
            token = reader.name("quoted")
            name = token.value[1:-1]
            if name in declared_builtins or name not in builtins:
                raise token.error("当前标准库无法签收这项内建声明")
            params, result = builtins[name][1:]
            reader.want("(")
            for index, typ in enumerate(params):
                if index:
                    reader.want(",")
                reader.name()
                reader.want(":")
                reader.want(typ)
            reader.want(")")
            reader.want("->")
            reader.want(result)
            reader.want(";")
            declared_builtins.add(name)
            continue
        is_entry = reader.take("入口口径")
        if not is_entry:
            reader.want("口径")
        token = reader.name("quoted")
        name = token.value[1:-1]
        if name in functions or name in builtins:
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
    def __init__(self, fn: Function, functions: dict[str, Function], target: str = "host",
                 builtins: dict | None = None):
        super().__init__(fn.body)
        self.bare = target == QEMU
        self.builtins = builtins if builtins is not None else (QEMU_BUILTINS if self.bare else HOST_BUILTINS)
        self.fn = fn
        self.functions = functions
        self.scopes: list[dict[str, Value]] = [{}]
        self.count = 0
        self.mutable: set[str] = set()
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
            if word.lower().startswith("0x"):
                digits = word[2:].lstrip("0") or "0"
                if len(digits) > 16:
                    raise token.error("字面量超出自然数的 64 位承接范围")
                return Value(f"0x{digits}u64", "自然数")
            digits = word.lstrip("0") or "0"
            if (len(digits), digits) > (20, "18446744073709551615"):
                raise token.error("字面量超出自然数的 64 位承接范围")
            return Value(digits + "u64", "自然数")
        if token.kind == "string":
            literal = rust_string(token)
            return Value(literal if self.bare else f"String::from({literal})", "文本")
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
                if self.bare:
                    return value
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
            if op in {"取整商", "留取余量"}:
                method = "checked_div" if op == "取整商" else "checked_rem"
                code = f'({a}).{method}({b}).unwrap_or_else(|| stop({token.line}, "除数必须大于零"))'
            elif op == "按字宽回绕加":
                code = f"({a}).wrapping_add({b})"
            elif op == "逐位左移":
                code = f"({a}).checked_shl(({b}).min(64) as u32).unwrap_or(0)"
            elif op == "带符号右移":
                code = f"((({a}) as i64 >> ({b}).min(63)) as u64)"
            elif op == "逐位右移":
                code = f"({a}).checked_shr(({b}).min(64) as u32).unwrap_or(0)"
            elif op == "续接":
                if self.bare:
                    raise token.error("启动目标只支持静态文本")
                code = f"({a} + &{b})"
            elif op in checked:
                code = f'({a}).{checked[op]}({b}).unwrap_or_else(|| stop({token.line}, "数值已超出自然数可交付范围"))'
            elif op in {"不代表", "不等于"}:
                code = f"({a} && !({b}))"
            else:
                symbol = {"按位与": "&", "按位或": "|", "按位异或": "^", "或": "||", "且": "&&", "不超过": "<=", "至少达到": ">=", "对齐到": "=="}[op]
                code = f"({a} {symbol} {b})"
            left = Value(code, result)
        return left

    def declare(self, name: Token, value: Value) -> None:
        self.lines.append(f"let {self.bind(name, value.type)} = {value.code};")

    def revise(self) -> None:
        token = self.name()
        binding = next((s[token.value] for s in reversed(self.scopes) if token.value in s), None)
        if binding is None or binding.code not in self.mutable:
            raise token.error("需要一项允许滚动复核的绑定")
        self.want("=")
        value = self.expression().require(binding.type, token)
        self.want(";")
        self.lines.append(f"{binding.code} = {value.code};")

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
        if name in self.builtins:
            symbol, params, typ = self.builtins[name]
            if len(args) != len(params):
                raise target.error(f"此口径需要 {len(params)} 项入参")
            codes = []
            for arg, param in zip(args, params):
                if param == "可交付正文":
                    if arg.type not in {"文本", "自然数"}:
                        raise target.error("终端输出只接收一份文本或自然数")
                else:
                    arg.require(param, target)
                codes.append(arg.code)
            value = Value(f"{symbol}({', '.join(codes)})", typ)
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
            elif self.take("本轮允许滚动复核的是"):
                name = self.name()
                self.want("=")
                value = self.expression()
                self.want(";")
                symbol = self.bind(name, value.type)
                self.mutable.add(symbol)
                self.lines.append(f"let mut {symbol} = {value.code};")
            elif self.take("将本轮口径更新为"):
                self.revise()
            elif self.take("只要下列依据仍然成立"):
                self.want(",")
                test = self.expression().require("判定", token)
                returned = test.code == "true"
                self.lines.append("loop {" if returned else f"while {test.code} {{")
                self.block()
                self.lines.append("}")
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

    def rust_type(self, typ: str) -> str:
        if self.bare and typ == "台账":
            raise self.fn.token.error("启动目标没有台账存储")
        if self.bare and typ == "文本":
            return "&'static str"
        return TYPES[typ]

    def compile(self) -> str:
        params = [f"{self.bind(token, typ)}: {self.rust_type(typ)}" for token, typ in self.fn.params]
        self.lines.append(f"fn {self.fn.symbol}({', '.join(params)}) -> {self.rust_type(self.fn.result)} {{")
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
    restore_host();
    if line == 0 { eprintln!("[FAILED] {reason}"); }
    else { eprintln!("[FAILED] 第 {line} 行：{reason}"); }
    std::process::exit(2)
}
"""


# Language ABI shared by kernels using the RV64 backend.
QEMU_SUPPORT = """
#[derive(Clone, Copy)]
struct Receipt { returned: bool, written: bool, failed: bool, read: bool }

#[derive(Clone, Copy)]
enum Outcome { Written, Read, Failed, Unknown }

fn text_size(text: &str) -> u64 { text.len() as u64 }

fn text_byte(text: &str, offset: u64) -> u64 {
    match text.as_bytes().get(offset as usize) {
        Some(&byte) => u64::from(byte),
        None => stop(0, "正文偏移超出当前字节范围。"),
    }
}

fn store_byte(address: u64, value: u64) -> Receipt {
    let byte = u8::try_from(value).unwrap_or_else(|_| stop(0, "写入值超出一个字节。"));
    mmio_write8(address, byte);
    Receipt { returned: true, written: true, failed: false, read: false }
}

#[panic_handler]
fn panic(_: &core::panic::PanicInfo<'_>) -> ! {
    stop(0, "内核异常，本轮交付到此为止。")
}
"""


def platform_bindings(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        abi = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CompileError(f"{path}: {exc}") from exc
    if not isinstance(abi, dict) or abi.keys() - {"imports", "exports"}:
        raise CompileError("平台接口只接受 imports 和 exports")
    names, symbols = set(QEMU_BUILTINS), set()
    for side, table in abi.items():
        if not isinstance(table, dict):
            raise CompileError(f"{side} 需要口径名与平台符号的对应表")
        for name, spec in table.items():
            if (not name or name in names or not isinstance(spec, list) or len(spec) != 2
                    or not isinstance(spec[0], str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", spec[0])
                    or spec[0] in symbols or type(spec[1]) is not int or not 0 <= spec[1] <= 8):
                raise CompileError(f"平台接口重复或无效：{name}")
            names.add(name)
            symbols.add(spec[0])
    return abi


def platform_glue(abi: dict, functions: dict[str, Function]) -> str:
    # Limit the C boundary to word-sized values. Rust references never cross it.
    glue = []
    for side, table in abi.items():
        for name, (symbol, count) in table.items():
            args = ", ".join(f"a{i}" for i in range(count))
            params = ", ".join(f"a{i}: u64" for i in range(count))
            if side == "imports":
                glue.append(f'fn import_{symbol}({params}) -> u64 {{'
                            f'extern "C" {{ #[link_name="{symbol}"] fn call({params}) -> u64; }}'
                            f'unsafe {{ call({args}) }} }}')
            else:
                fn = functions.get(name)
                if not fn or fn.result != "自然数" or [t for _, t in fn.params] != ["自然数"] * count:
                    raise CompileError(f"平台导出口径「{name}」需要 {count} 个自然数并交回自然数")
                glue.append(f'#[export_name="{symbol}"] pub extern "C" fn export_{symbol}({params}) -> u64 '
                            f'{{ {fn.symbol}({args}) }}')
    return "\n".join(glue)


def translate(source: str, target: str = "host", abi: dict | None = None) -> str:
    abi = abi or {}
    builtins = HOST_BUILTINS
    if target == QEMU:
        builtins = dict(QEMU_BUILTINS)
        for name, (symbol, count) in abi.get("imports", {}).items():
            builtins[name] = ("import_" + symbol, ["自然数"] * count, "自然数")
    functions = declarations(tokenize(source), builtins)
    entry = next(fn.symbol for fn in functions.values() if fn.entry)
    if target == QEMU:
        fault = functions.get("登记内核停驻原因")
        if fault and ([typ for _, typ in fault.params] != ["文本"] or fault.result != "写入回执"):
            raise fault.token.error("停驻原因口径需要一份文本，交回写入回执")
        report = ""
        if fault:
            report = f"""
                use core::sync::atomic::{{AtomicBool, Ordering}};
                static REPORTING: AtomicBool = AtomicBool::new(false);
                if !REPORTING.swap(true, Ordering::Relaxed) {{ let _ = {fault.symbol}(reason); }}
            """
        return "\n".join([
            QEMU_SUPPORT, platform_glue(abi, functions),
            f"fn stop(_: usize, reason: &'static str) -> ! {{ {report} park() }}",
            *(Body(fn, functions, target, builtins).compile() for fn in functions.values()),
            f'#[no_mangle] pub extern "C" fn long_kernel_entry() -> ! {{ let _ = {entry}(); park() }}',
        ])
    chunks = [RUNTIME]
    uses_library = any(
        fn.result == "台账" or any(t == "台账" for _, t in fn.params) or
        any(t.kind == "quoted" and t.value[1:-1] in BUILTINS for t in fn.body)
        for fn in functions.values()
    )
    chunks.append(Path(__file__).with_name("interactive.rs").read_text(encoding="utf-8")
                  if uses_library else "fn restore_host() {}")
    chunks.extend(Body(fn, functions).compile() for fn in functions.values())
    chunks.append(f"""fn main() {{
        let status = match {entry}() {{
            Outcome::Written | Outcome::Read => 0, Outcome::Failed => 1, Outcome::Unknown => 2
        }};
        restore_host();
        std::process::exit(status)
    }}""")
    return "\n".join(chunks)


def native(code: str, folder: Path, target: str = "host", platform: Path | None = None,
           rv64i: bool = False, rv64gc: bool = False) -> Path:
    compiler = shutil.which("rustc")
    if compiler is None:
        raise CompileError("原生编译需要 PATH 中可用的 rustc")
    generated = folder / "program.rs"
    binary = folder / "program"
    flags = []
    if target == QEMU:
        if platform is None:
            raise CompileError("qemu-rv64 构建需要内核项目的平台目录")
        linker_script = (platform / "kernel.ld").resolve()
        if not linker_script.is_file():
            raise CompileError(f"找不到链接脚本 {linker_script}")
        code = (platform / "runtime.rs").read_text(encoding="utf-8") + "\n" + code
        triple = "riscv64gc-unknown-none-elf" if rv64gc else QEMU_TRIPLE
        flags = ["--target", triple, "-C", "panic=abort", "-C", "relocation-model=static",
                 "-C", "code-model=medium", "-C", f"link-arg=-T{linker_script}"]
        if rv64i:
            flags += ["-C", "target-feature=-m,-a,-c,-zca,-zaamo,-zalrsc", "-C", "link-arg=--no-relax"]
    generated.write_text(code, encoding="utf-8")
    result = subprocess.run([compiler, "--edition=2021", "-O", *flags, str(generated), "-o", str(binary)])
    if result.returncode:
        raise CompileError("原生后端未形成产物，详见 rustc 诊断")
    return binary


def main() -> int:
    parser = argparse.ArgumentParser(prog="long_bin", description="GPT-slop_long 原生编译器")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in [("check", "核验语法、类型与返回路径"), ("run", "编译并运行"), ("build", "生成目标可执行文件")]:
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("source", type=Path)
        if name in {"check", "build"}:
            sub.add_argument("--target", choices=("host", QEMU), default="host")
            sub.add_argument("--platform-dir", type=Path, help="qemu-rv64 平台文件目录，默认在源码旁的 platform/")
        if name == "build":
            isa = sub.add_mutually_exclusive_group()
            isa.add_argument("--rv64i", action="store_true", help="仅生成 RV64I 指令，供软件模拟客机使用")
            isa.add_argument("--rv64gc", action="store_true", help="生成 RV64GC 硬浮点目标")
            sub.add_argument("-o", "--output", type=Path)
    args = parser.parse_args()
    source = args.source
    try:
        target = getattr(args, "target", "host")
        platform = getattr(args, "platform_dir", None)
        if platform is not None and target != QEMU:
            raise CompileError("--platform-dir 仅适用于 qemu-rv64")
        platform = platform or source.parent / "platform"
        abi = platform_bindings(platform / "abi.json") if target == QEMU else {}
        code = translate(source.read_text(encoding="utf-8"), target, abi)
        if args.command == "check":
            return 0
        if args.command == "run":
            with tempfile.TemporaryDirectory(prefix="long-bin-") as tmp:
                return subprocess.run([native(code, Path(tmp))]).returncode
        if args.rv64i and target != QEMU:
            raise CompileError("--rv64i 仅适用于 qemu-rv64")
        if args.rv64gc and target != QEMU:
            raise CompileError("--rv64gc 仅适用于 qemu-rv64")
        output = args.output or source.with_suffix(".elf" if target == QEMU else "")
        if output.resolve() in {source.resolve(), Path(__file__).resolve(), Path(sys.argv[0]).resolve()}:
            raise CompileError("输出路径与源码或编译器重合，请用 -o 单独指定产物")
        with tempfile.TemporaryDirectory(prefix=".long-bin-", dir=output.parent) as tmp:
            binary = native(code, Path(tmp), target, platform, args.rv64i, args.rv64gc)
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
