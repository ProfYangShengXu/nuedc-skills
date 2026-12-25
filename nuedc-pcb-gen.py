#!/usr/bin/env python3
"""
nuedc-pcb-gen.py — 全国大学生电子设计竞赛 PCB 参数计算工具

已实现（本脚本只做参数计算，不出图/不导出）:
  1. Buck 降压变换器参数计算（占空比 / 电感 / 输出电容 / 器件耐压）
  2. Boost 升压变换器参数计算
  3. 同相运放增益与 dB 换算

元件库 LCSC_PARTS 仅供查料号参考，未与计算流程耦合。
原理图/布局 SVG 见 nuedc-pcb-svg.py 与 nuedc-pcb-place.py。

用法:
    # 列出支持的电路模板
    python nuedc-pcb-gen.py --list-templates

    # 生成 Buck 降压电路
    python nuedc-pcb-gen.py buck --vin 12 --vout 3.3 --iout 2 --fsw 500k

    # 生成 Boost 升压电路
    python nuedc-pcb-gen.py boost --vin 5 --vout 12 --iout 1

    # 运放增益计算 (同相放大)
    python nuedc-pcb-gen.py opamp --r1 10000 --rf 100000
"""

import sys
import math

# dB 换算常数: dB = 20 * log10(ratio)
DB_SCALE = 20

# 数值后缀 -> 倍率（用数值乘法，避免 '0.5k' 被字符串替换成 '0.5000' 后截断成 0）
NUM_SUFFIX = {'k': 1000, 'm': 1000000}

# 电感电流纹波系数 (ΔIL / Iout) 与选型余量、输出电容纹波上限
RIPPLE_RATIO = 0.3    # 30% 纹波
L_MARGIN = 1.2        # 电感取值留 20% 余量
COUT_RIPPLE = 0.01    # 输出电压纹波 1%


def _num(text, default, name):
    """把命令行字符串转成 float；非法输入回退到 default 并提示"""
    try:
        return float(text)
    except (TypeError, ValueError):
        print(f"[!] {name} 不是合法数字: {text!r}，使用默认值 {default}")
        return default


def _num_suffix(text, default, name):
    """解析带 k/m 倍率后缀的数值（如 '10k' -> 10000）；仅识别末尾单个后缀"""
    v, mult = text.strip().lower(), 1
    for suffix in sorted(NUM_SUFFIX, key=len, reverse=True):
        if v.endswith(suffix):
            mult *= NUM_SUFFIX[suffix]
            v = v[: -len(suffix)]
            break
    return _num(v, default, name) * mult

# ═════════════════════════════════════════════════
# 1. 电路元件数据库 (立创商城料号)
# 注意: 本表为纯数据参考，当前无任何代码读取它（见模块 docstring 说明），
#       保留是因为它是完整料号清单，供人工查料使用。
# ═════════════════════════════════════════════════

LCSC_PARTS = {
    # ── 主控 ──
    "STM32F103C8T6": {"lcsc": "C8329", "pkg": "LQFP-48", "desc": "STM32F103C8T6 ARM Cortex-M3 72MHz"},
    "STM32F407VGT6": {"lcsc": "C8299", "pkg": "LQFP-100", "desc": "STM32F407VGT6 Cortex-M4 168MHz"},
    "TMS320F28027": {"lcsc": "C181138", "pkg": "TQFP-48", "desc": "C2000 Piccolo 32-bit MCU"},

    # ── 电源 ──
    "AMS1117-3.3": {"lcsc": "C6186", "pkg": "SOT-223", "desc": "3.3V LDO 1A"},
    "AMS1117-5.0": {"lcsc": "C8361", "pkg": "SOT-223", "desc": "5.0V LDO 1A"},
    "LM2596S-ADJ": {"lcsc": "C16713", "pkg": "TO-263-5", "desc": "Buck DC-DC 3A Adj"},
    "LM5117": {"lcsc": "C965919", "pkg": "HTSSOP-20", "desc": "Buck Controller"},
    "IR2104": {"lcsc": "C51525", "pkg": "DIP-8", "desc": "Half-Bridge Driver"},

    # ── 运放比较器 ──
    "LM358": {"lcsc": "C7250", "pkg": "DIP-8/SOP-8", "desc": "Dual Op-Amp"},
    "LMV358": {"lcsc": "C8171", "pkg": "SOP-8", "desc": "Low Voltage Rail-to-Rail Op-Amp"},
    "TLV2372": {"lcsc": "C8944", "pkg": "SOP-8", "desc": "RRIO Op-Amp 3MHz"},
    "LM393": {"lcsc": "C7459", "pkg": "DIP-8/SOP-8", "desc": "Dual Comparator"},

    # ── 功率 ──
    "IRF3205": {"lcsc": "C4294", "pkg": "TO-220", "desc": "N-MOS 55V 110A"},
    "IRF5305": {"lcsc": "C12393", "pkg": "TO-220", "desc": "P-MOS 55V 31A"},
    "IRFZ44N": {"lcsc": "C324685", "pkg": "TO-220", "desc": "N-MOS 55V 49A"},
    "L298N": {"lcsc": "C105178", "pkg": "MultiWatt-15", "desc": "Dual H-Bridge"},

    # ── 传感器 ──
    "HC-SR04": {"lcsc": "C124758", "pkg": "Module", "desc": "Ultrasonic Module"},
    "TCRT5000": {"lcsc": "C95909", "pkg": "Module", "desc": "IR Reflective Sensor"},
    "MPU6050": {"lcsc": "C8310", "pkg": "QFN-24", "desc": "6-Axis IMU"},

    # ── 无源 ──
    "RES_0603": {"lcsc": "C25487", "pkg": "0603", "desc": "Resistor 1%%"},
    "CAP_0603": {"lcsc": "C15850", "pkg": "0603", "desc": "MLCC"},
    "CAP_ELECT": {"lcsc": "C106633", "pkg": "D5x11", "desc": "Electrolytic Cap"},
    "INDUCTOR_CD54": {"lcsc": "C95901", "pkg": "CD54", "desc": "Power Inductor"},
    "DIODE_SS34": {"lcsc": "C8673", "pkg": "SMA", "desc": "Schottky 40V 3A"},
    "DIODE_1N4148": {"lcsc": "C14668", "pkg": "SOD-123", "desc": "Fast Switching"},
}

# ═════════════════════════════════════════════════
# 2. 电路计算器
# ═════════════════════════════════════════════════

def calc_buck(vin, vout, iout, fsw):
    """Buck 降压电路参数计算"""
    # vout >= vin 时 (vin-vout) 为负，会算出负电感（CLI 有校验，内部调用则没有）
    if vout >= vin:
        raise ValueError(f"Buck 需要 vout < vin（当前 {vin}V -> {vout}V）")
    d = vout / vin  # 占空比
    l_min = (vin - vout) * d / (fsw * iout * RIPPLE_RATIO)
    l = l_min * L_MARGIN
    cout_min = iout * d / (fsw * vout * COUT_RIPPLE)
    return {
        "duty": round(d, 3),
        "l_min_uh": round(l_min * 1e6, 1),
        "l_uh": round(l * 1e6, 1),
        "cout_min_uf": round(cout_min * 1e6, 1),
        "diode_if": iout * 1.5,
        "mos_vds": vin * 1.5,
    }

def calc_boost(vin, vout, iout, fsw):
    """Boost 升压电路参数计算"""
    # vout <= vin 时占空比 1-vin/vout 为负，会算出负电感/负电容（CLI 有校验，
    # 但被 nuedc-pcb-svg.py 等内部调用时没有），这里显式拒绝而不是产出负数
    if vout <= vin:
        raise ValueError(f"Boost 需要 vout > vin（当前 {vin}V -> {vout}V）")
    d = 1 - vin / vout
    l_min = vin * d / (fsw * iout * RIPPLE_RATIO)
    l = l_min * L_MARGIN
    cout_min = iout * d / (fsw * vout * COUT_RIPPLE)
    return {
        "duty": round(d, 3),
        "l_min_uh": round(l_min * 1e6, 1),
        "l_uh": round(l * 1e6, 1),
        "cout_min_uf": round(cout_min * 1e6, 1),
        "diode_if": iout * 1.5,
        "mos_vds": vout * 1.5,
    }

def calc_opamp_gain(r1, rf):
    """同相放大增益"""
    return 1 + rf / r1


# 已实现的计算/生成器: 模板名 -> 说明
IMPLEMENTED_TEMPLATES = {
    "buck": "降压变换器参数计算",
    "boost": "升压变换器参数计算",
    "opamp": "同相放大增益计算",
}


def main():
    """CLI 入口"""
    if "--help" in sys.argv or "-h" in sys.argv or len(sys.argv) < 2:
        print(__doc__)
        print("Shortcuts: buck, boost, opamp, --list-templates")
        return
    cmd = sys.argv[1]
    # ── 默认参数 ──
    DEFAULT_VIN, DEFAULT_VOUT = 12.0, 3.3
    DEFAULT_IOUT, DEFAULT_FSW = 2.0, 500000
    DEFAULT_R1, DEFAULT_RF = 10000, 100000
    vin, vout, iout, fsw = DEFAULT_VIN, DEFAULT_VOUT, DEFAULT_IOUT, DEFAULT_FSW
    for i, a in enumerate(sys.argv):
        if a in ("--vin", "--vout", "--iout", "--fsw") and (
                i + 1 >= len(sys.argv) or sys.argv[i + 1].startswith("--")):
            print(f"[!] {a} 缺少参数")
            return
        if i + 1 >= len(sys.argv):
            continue
        arg = sys.argv[i + 1]
        if a == "--vin": vin = _num(arg, vin, "--vin")
        if a == "--vout": vout = _num(arg, vout, "--vout")
        if a == "--iout": iout = _num(arg, iout, "--iout")
        if a == "--fsw":
            fsw = int(_num_suffix(arg, fsw, "--fsw"))
    if cmd == "buck":
        if vin <= 0 or vout <= 0 or iout <= 0 or fsw <= 0:
            print("[!] 参数必须为正数 (--vin/--vout/--iout/--fsw)")
            return
        if vout >= vin:
            print(f"[!] Buck 需满足 vout < vin (当前 {vout}V >= {vin}V)，请用 boost")
            return
        r = calc_buck(vin, vout, iout, fsw)
        print(f"Buck {int(vin)}V -> {vout}V @ {iout}A ({fsw/1000:g}kHz)")
        for k, v in r.items(): print(f"  {k:15s}: {v}")
    elif cmd == "boost":
        if vin <= 0 or vout <= 0 or iout <= 0 or fsw <= 0:
            print("[!] 参数必须为正数 (--vin/--vout/--iout/--fsw)")
            return
        if vout <= vin:
            print(f"[!] Boost 需满足 vout > vin (当前 {vout}V <= {vin}V)，请用 buck")
            return
        r = calc_boost(vin, vout, iout, fsw)
        print(f"Boost {int(vin)}V -> {vout}V @ {iout}A ({fsw/1000:g}kHz)")
        for k, v in r.items(): print(f"  {k:15s}: {v}")
    elif cmd == "opamp":
        r1, rf = DEFAULT_R1, DEFAULT_RF
        for i, a in enumerate(sys.argv):
            if a in ("--r1", "--rf") and (
                    i + 1 >= len(sys.argv) or sys.argv[i + 1].startswith("--")):
                print(f"[!] {a} 缺少参数")
                return
            if i + 1 >= len(sys.argv):
                continue
            if a == "--r1": r1 = _num_suffix(sys.argv[i + 1], r1, "--r1")
            if a == "--rf": rf = _num_suffix(sys.argv[i + 1], rf, "--rf")
        if r1 <= 0 or rf < 0:
            print("[!] 电阻必须为正数 (--r1/--rf)")
            return
        if rf < r1:  # 同相放大增益恒 >= 1，Rf<R1 时增益 <2，多半是单位写错
            print(f"[!] 提示: Rf({rf:g}) < R1({r1:g})，增益仅 {1 + rf / r1:.2f}，请确认单位 (k/m)")
        gain = calc_opamp_gain(r1, rf)
        print(f"Op-Amp: R1={r1/1000:.0f}k Rf={rf/1000:.0f}k"
              f" Gain={gain:.1f} ({DB_SCALE*math.log10(gain):.1f}dB)")
    elif cmd == "--list-templates":
        print("已实现的计算模板:")
        for name, desc in IMPLEMENTED_TEMPLATES.items():
            print(f"  {name:12s} — {desc}")
    else:
        print(f"Unknown: {cmd}")
        print(f"Available: {', '.join(IMPLEMENTED_TEMPLATES)}")


if __name__ == "__main__":
    main()
