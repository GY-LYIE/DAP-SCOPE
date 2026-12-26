import hashlib
from dataclasses import dataclass

from .acquisition import FORMATS, MAX_RTT_FIELDS, Channel, RTTField


@dataclass(frozen=True)
class SymbolGroup:
    path: str
    address: int


@dataclass(frozen=True)
class Symbol:
    name: str
    address: int
    size: int
    kind: str | None = None
    groups: tuple[SymbolGroup, ...] = ()


@dataclass(frozen=True)
class FirmwareStamp:
    mtime_ns: int
    size: int
    sha256: str


@dataclass(frozen=True)
class RelinkResult:
    channels: tuple[Channel, ...]
    changed: tuple[str, ...]
    invalid: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class FrameStructure:
    """固件中可直接作为 RTT 定长帧的标量结构体。"""

    name: str
    size: int
    fields: tuple[RTTField, ...]


@dataclass(frozen=True)
class FrameStructureScan:
    structures: tuple[FrameStructure, ...] = ()
    # 仅记录成员都为受支持标量、但因对齐填充等原因被跳过的具名结构体。
    rejected: tuple[tuple[str, str], ...] = ()


def firmware_stamp(path) -> FirmwareStamp | None:
    # 修改时间或文件内容任一变化都会产生不同指纹；文件不可读时返回 None。
    try:
        stat = path.stat()
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return FirmwareStamp(stat.st_mtime_ns, stat.st_size, digest.hexdigest())


def relink_channels(channels: list[Channel], symbols: list[Symbol]) -> RelinkResult:
    # 固件重新链接后 RAM 地址可能整体移动，按变量名从新符号表恢复地址。
    by_name: dict[str, list[Symbol]] = {}
    for symbol in symbols:
        by_name.setdefault(symbol.name, []).append(symbol)
    kept: list[Channel] = []
    changed: list[str] = []
    invalid: list[tuple[str, str]] = []

    def compatible(channel: Channel, symbol: Symbol) -> bool:
        if symbol.kind is not None:
            return symbol.kind == channel.kind
        return symbol.size == FORMATS[channel.kind].size

    for channel in channels:
        candidates = by_name.get(channel.name, [])
        if not candidates:
            invalid.append((channel.name, "固件符号表中找不到该变量"))
            continue
        if len(candidates) > 1:
            matches = [symbol for symbol in candidates if compatible(channel, symbol)]
            if len(matches) != 1:
                invalid.append((channel.name, "固件中存在多个同名符号"))
                continue
            symbol = matches[0]
        else:
            symbol = candidates[0]
        if symbol.kind is not None and symbol.kind != channel.kind:
            invalid.append((channel.name, f"类型已变化：{channel.kind} → {symbol.kind}"))
            continue
        if symbol.kind is None and symbol.size != FORMATS[channel.kind].size:
            invalid.append((channel.name, f"宽度已变化：{FORMATS[channel.kind].size} → {symbol.size} 字节"))
            continue
        if symbol.address != channel.address:
            changed.append(channel.name)
        kept.append(Channel(channel.name, symbol.address, channel.kind))
    return RelinkResult(tuple(kept), tuple(changed), tuple(invalid))


def _attribute(die, name):
    attr = die.attributes.get(name)
    return attr.value if attr is not None else None


def _name(die, key="DW_AT_name") -> str:
    value = _attribute(die, key)
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else ""


def _variable_info(die):
    # 变量的名称和类型有时由声明或抽象定义提供，地址取自具体变量。
    name = linkage = ""
    type_die = None
    seen = set()
    while die is not None and die.offset not in seen:
        seen.add(die.offset)
        name = name or _name(die)
        linkage = linkage or _name(die, "DW_AT_linkage_name") or _name(die, "DW_AT_MIPS_linkage_name")
        if type_die is None and "DW_AT_type" in die.attributes:
            type_die = die.get_DIE_from_attribute("DW_AT_type")
        ref = next((key for key in ("DW_AT_specification", "DW_AT_abstract_origin") if key in die.attributes), None)
        die = die.get_DIE_from_attribute(ref) if ref else None
    return name or linkage, linkage, type_die


def _base_type(die):
    # typedef 和限定符只改变类型名称或访问规则，实际采样宽度仍由底层类型提供。
    seen = set()
    while die is not None and die.tag in ("DW_TAG_typedef", "DW_TAG_const_type", "DW_TAG_volatile_type",
                                          "DW_TAG_restrict_type", "DW_TAG_atomic_type"):
        if die.offset in seen or "DW_AT_type" not in die.attributes:
            return None
        seen.add(die.offset)
        die = die.get_DIE_from_attribute("DW_AT_type")
    return die


def _operation(parser, expression):
    if isinstance(expression, (list, bytes)):
        try:
            ops = parser.parse_expr(expression)
        except KeyError:  # 当前解析器不认识的操作无法解析为固定地址。
            return None
        if len(ops) == 1:
            return ops[0]
    return None


def _variable_address(die, parser):
    op = _operation(parser, _attribute(die, "DW_AT_location"))
    if op is None:
        return None
    if op.op_name == "DW_OP_addr":
        return op.args[0]
    if op.op_name == "DW_OP_addrx":
        return die.cu.dwarfinfo.get_addr(die.cu, op.args[0])
    return None


def _member_offset(member, parser):
    # 位域需要移位及符号扩展，不能把所在存储单元当作成员原值读取。
    if "DW_AT_bit_size" in member.attributes or "DW_AT_bit_offset" in member.attributes:
        return None
    offset = member.attributes.get("DW_AT_data_member_location")
    if offset is not None:
        if isinstance(offset.value, int) and offset.form not in ("DW_FORM_sec_offset", "DW_FORM_loclistx"):
            return offset.value
        op = _operation(parser, offset.value)
        return op.args[0] if op is not None and op.op_name == "DW_OP_plus_uconst" else None
    bits = _attribute(member, "DW_AT_data_bit_offset")
    if isinstance(bits, int):
        return bits // 8 if bits % 8 == 0 else None
    # 普通成员位于对象起点时可以省略偏移，静态成员声明不占用对象内存。
    return None if _attribute(member, "DW_AT_declaration") or _attribute(member, "DW_AT_external") else 0


def _scalar_kind(die):
    if die.tag not in ("DW_TAG_base_type", "DW_TAG_enumeration_type"):
        return None
    encoding = _attribute(die, "DW_AT_encoding")
    size = _attribute(die, "DW_AT_byte_size")
    if die.tag == "DW_TAG_enumeration_type" and encoding is None and "DW_AT_type" in die.attributes:
        base = _base_type(die.get_DIE_from_attribute("DW_AT_type"))
        if base is not None:
            encoding = _attribute(base, "DW_AT_encoding")
            size = size or _attribute(base, "DW_AT_byte_size")
    # DW_ATE_boolean、float、signed、signed_char、unsigned、unsigned_char 的编码。
    prefix = {2: "u", 4: "f", 5: "i", 6: "i", 7: "u", 8: "u"}.get(encoding)
    kind = f"{prefix}{size * 8}" if prefix and isinstance(size, int) else None
    return kind if kind in FORMATS else None


def _sample_members(die, name, address, end, parser, groups=(), parents=frozenset()):
    die = _base_type(die)
    if die is None or die.offset in parents or address >= end:
        return
    if die.tag in ("DW_TAG_structure_type", "DW_TAG_class_type", "DW_TAG_union_type"):
        size = _attribute(die, "DW_AT_byte_size")
        end = min(end, address + size) if isinstance(size, int) else end
        # 同名结构体按基址区分，匿名聚合成员沿用上一级路径。
        if not groups or groups[-1].path != name:
            groups = (*groups, SymbolGroup(name, address))
        for member in die.iter_children():
            if member.tag != "DW_TAG_member" or "DW_AT_type" not in member.attributes:
                continue
            offset = _member_offset(member, parser)
            if offset is None or offset < 0:
                continue
            member_name = _name(member)
            path = f"{name}.{member_name}" if member_name else name
            # 逐级累加成员偏移，并始终限制在所属对象的边界之内。
            yield from _sample_members(member.get_DIE_from_attribute("DW_AT_type"), path,
                                       address + offset, end, parser, groups, parents | {die.offset})
        return
    kind = _scalar_kind(die)
    if kind is not None:
        size = FORMATS[kind].size
        if address + size <= end:
            yield Symbol(name, address, size, kind, groups)


def _dwarf_symbols(elf, writable, objects):
    from elftools.common.exceptions import DWARFError, ELFError
    from elftools.dwarf.dwarf_expr import DWARFExprParser

    typed = {}
    covered = set()
    dwarf = elf.get_dwarf_info()
    for cu in dwarf.iter_CUs():
        parser = DWARFExprParser(cu.structs)
        for die in cu.iter_DIEs():
            if die.tag != "DW_TAG_variable" or "DW_AT_location" not in die.attributes:
                continue
            try:
                address = _variable_address(die, parser)
                if address is None:
                    continue
                end = next((high for low, high in writable.values() if low <= address < high), None)
                if end is None:
                    continue
                name, linkage, type_die = _variable_info(die)
                if not name or type_die is None:
                    continue
                object_size = objects.get((linkage, address)) or objects.get((name, address))
                if object_size is not None:
                    end = min(end, address + object_size)
                members = list(_sample_members(type_die, name, address, end, parser))
                covered.update(((name, address), (linkage, address)))
                for member in members:
                    typed[member.name, member.address] = member
            except (DWARFError, ELFError, KeyError, ValueError):
                # 跳过无法解释的单个调试项，仍可使用其余变量及符号表。
                continue
    return typed, covered


def find_symbol_address(path, names=("_SEGGER_RTT", "SEGGER_RTT")) -> int | None:
    # 从 ELF 符号表查找 RTT 控制块等固定符号地址，不依赖 DWARF 调试信息。
    try:
        from elftools.elf.elffile import ELFFile
    except ImportError as exc:
        raise RuntimeError("查找固件符号需要安装 requirements.txt 中的 pyelftools。") from exc

    with open(path, "rb") as stream:
        elf = ELFFile(stream)
        for section_name in (".symtab", ".dynsym"):
            table = elf.get_section_by_name(section_name)
            if table is None:
                continue
            for entry in table.iter_symbols():
                if entry.name in names and entry["st_shndx"] != "SHN_UNDEF":
                    address = int(entry["st_value"])
                    if address:
                        return address
    return None


def _structure_fields(die, parser):
    # 返回 (字段列表, 跳过原因)；不适合作为 RTT 帧的结构返回 (None, "")。
    size = _attribute(die, "DW_AT_byte_size")
    if not isinstance(size, int) or size <= 0:
        return None, ""
    members = [child for child in die.iter_children()
               if child.tag == "DW_TAG_member"
               and not _attribute(child, "DW_AT_declaration")
               and not _attribute(child, "DW_AT_external")]
    if not members or len(members) > MAX_RTT_FIELDS:
        return None, ""
    fields = []
    names = set()
    expected = 0
    for member in members:
        if "DW_AT_type" not in member.attributes:
            return None, ""
        try:
            type_die = _base_type(member.get_DIE_from_attribute("DW_AT_type"))
        except (KeyError, ValueError):
            return None, ""
        kind = _scalar_kind(type_die) if type_die is not None else None
        offset = _member_offset(member, parser)
        if kind is None or offset is None:
            return None, ""
        name = _name(member)
        if not name or name in names:
            return None, "字段名称缺失或重复"
        if offset != expected:
            return None, "成员之间存在对齐填充（建议使用 #pragma pack(1)）"
        try:
            field = RTTField(name, kind)
        except ValueError:
            return None, ""
        names.add(name)
        fields.append(field)
        expected += FORMATS[kind].size
    if expected != size:
        return None, f"结构体末尾存在对齐填充（sizeof={size} 字节，字段合计 {expected} 字节）"
    return tuple(fields), ""


def load_frame_structures(path) -> FrameStructureScan:
    """解析 ELF/AXF 的 DWARF 结构体，返回无填充、全标量成员的帧结构体候选。"""
    try:
        from elftools.elf.elffile import ELFFile
    except ImportError as exc:
        raise RuntimeError("匹配固件结构体需要安装 requirements.txt 中的 pyelftools。") from exc
    try:
        from elftools.common.exceptions import DWARFError, ELFError
        from elftools.dwarf.dwarf_expr import DWARFExprParser
    except ImportError as exc:
        raise RuntimeError("匹配固件结构体需要安装 requirements.txt 中的 pyelftools。") from exc

    with open(path, "rb") as stream:
        try:
            elf = ELFFile(stream)
        except ELFError as exc:
            raise ValueError("请选择已链接的 32 位小端 Arm ELF / AXF 固件。") from exc
        if not (elf.elfclass == 32 and elf.little_endian
                and elf.header["e_machine"] == "EM_ARM"
                and elf.header["e_type"] == "ET_EXEC"):
            raise ValueError("请选择已链接的 32 位小端 Arm ELF / AXF 固件。")
        try:
            if not elf.has_dwarf_info(strict=True):
                return FrameStructureScan()
            dwarf = elf.get_dwarf_info()
        except (DWARFError, ELFError):
            return FrameStructureScan()
        found = {}
        rejected = {}
        for cu in dwarf.iter_CUs():
            try:
                parser = DWARFExprParser(cu.structs)
                # 匿名帧结构体（typedef struct { ... } SampleFrame）的名称来自 typedef。
                aliases = {}
                for die in cu.iter_DIEs():
                    if die.tag != "DW_TAG_typedef" or "DW_AT_type" not in die.attributes:
                        continue
                    alias = _name(die)
                    if not alias:
                        continue
                    try:
                        target = _base_type(die.get_DIE_from_attribute("DW_AT_type"))
                    except (KeyError, ValueError):
                        continue
                    if target is not None and target.tag in ("DW_TAG_structure_type", "DW_TAG_class_type"):
                        aliases.setdefault(target.offset, []).append(alias)
                for die in cu.iter_DIEs():
                    if die.tag not in ("DW_TAG_structure_type", "DW_TAG_class_type"):
                        continue
                    if _attribute(die, "DW_AT_declaration"):
                        continue
                    alias_names = sorted(aliases.get(die.offset, ()))
                    name = alias_names[0] if alias_names else _name(die)
                    if not name:
                        continue
                    fields, reason = _structure_fields(die, parser)
                    if fields is None:
                        if reason:
                            rejected.setdefault(name, reason)
                        continue
                    size = _attribute(die, "DW_AT_byte_size")
                    found[name, fields] = FrameStructure(name, size, fields)
                    rejected.pop(name, None)
            except (DWARFError, ELFError, KeyError, ValueError):
                # 跳过无法解释的单个编译单元，其余候选仍可匹配。
                continue
    structures = tuple(sorted(found.values(),
                              key=lambda item: (item.name.lower(), item.size,
                                                tuple((field.name, field.kind) for field in item.fields))))
    return FrameStructureScan(structures, tuple(sorted(rejected.items())))


def load_symbols(path) -> list[Symbol]:
    try:
        from elftools.elf.elffile import ELFFile
    except ImportError as exc:
        raise RuntimeError("导入 ELF / AXF 需要安装 requirements.txt 中的 pyelftools。") from exc

    with open(path, "rb") as stream:
        elf = ELFFile(stream)
        if not (elf.elfclass == 32 and elf.little_endian and
                elf.header["e_machine"] == "EM_ARM" and elf.header["e_type"] == "ET_EXEC"):
            raise ValueError("请选择已链接的 32 位小端 Arm ELF / AXF 固件。")
        # SHF_ALLOC | SHF_WRITE 选取运行时可写段，覆盖 .data、.bss 等 RAM 变量。
        writable = {index: (section["sh_addr"], section["sh_addr"] + section["sh_size"])
                    for index, section in enumerate(elf.iter_sections()) if (section["sh_flags"] & 0x3) == 0x3}
        table = elf.get_section_by_name(".symtab")
        objects = {}
        if table is not None:
            for entry in table.iter_symbols():
                if (entry["st_info"]["type"] == "STT_OBJECT" and entry["st_shndx"] in writable
                        and entry.name and entry["st_size"]):
                    objects[entry.name, entry["st_value"]] = entry["st_size"]
        symbols, covered = {}, set()
        if elf.has_dwarf_info(strict=True):
            symbols, covered = _dwarf_symbols(elf, writable, objects)
        # 缺少 DWARF 时符号表只能校验宽度，类型交给用户确认，避免把 float 当成整数。
        for (name, address), size in objects.items():
            if size in (1, 2, 4) and (name, address) not in covered:
                symbols.setdefault((name, address), Symbol(name, address, size))
    if not symbols:
        raise ValueError("固件中没有可采样的 RAM 变量。请使用保留 DWARF 调试信息的 ELF / AXF 文件。")
    return sorted(symbols.values(), key=lambda symbol: (symbol.name, symbol.address))
