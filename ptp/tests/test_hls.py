"""
AI-generated (Claude, Anthropic); review before relying on it.

Tests for the HLS backend.
Phase 1: hls_ref (evaluating hls_tables() only) must agree with golden on every packet, the tables
must be well-formed, and the emitted header must be valid C++.
Phase 2: generate(backend="hls") writes a complete project, the CLI and runner plumbing work without
Vitis (using a fake vitis-run), and csim agrees with the vectors (marked `hls`, needs vitis-run).
Phase 3: hls_report finds and parses csynth reports (fixture copied from a real 2023.2 run), the runner
and CLI surface them, and csynth on the example meets II=1 and the clock target (marked `hls`).
Phase 4a: designs with token comparators (const and port) export a TOKENS table, hls_ref agrees with
golden under the chosen port values, ptp_tokens.h / tb_ports.h are generated, and the generated
token_bits() agrees with golden when compiled with g++ against a functional ap_uint stub.
Phase 4b: form B (field extraction) exports extraction tables that reproduce the signatures,
hls_ref returns golden's field tuple, and the form-B designs generate and csim like form A.
"""

import glob
import itertools
import os
import shutil
import stat
import subprocess

import pytest

from ptp import (
    design,
    emit_hls,
    golden,
    hls_ref,
    hls_report,
    hls_run,
    pir,
    run,
    vectors,
)
from ptp.tests.test_ptp import ALL, DATA, IDS, REAL

SUPPORTED = ALL + [
    (hex_path, json_path, None, None) for _name, hex_path, json_path in REAL
]
SUPPORTED_IDS = IDS + [name for name, _hex, _json in REAL]

FORMB_DATA = os.path.join(DATA, "formb")
FORMB_NAMES = ["tok_formb"] + sorted(
    os.path.basename(path)[: -len(".json")]
    for path in glob.glob(os.path.join(FORMB_DATA, "*.json"))
)


def _formb_case(name):
    directory = DATA if name == "tok_formb" else FORMB_DATA
    base = os.path.join(directory, name)
    return (base + ".hex", base + ".json", None, None)


FORMB_CASES = [_formb_case(name) for name in FORMB_NAMES]

TOKEN_NAMES = ["tok_const", "tok_port"]
TOKEN_CASES = [
    (os.path.join(DATA, name + ".hex"), os.path.join(DATA, name + ".json"), None, None)
    for name in TOKEN_NAMES
]
# hls_ref needs the port values for these, so plain test_parity leaves them out
WITH_TOKENS = SUPPORTED + TOKEN_CASES
WITH_TOKENS_IDS = SUPPORTED_IDS + TOKEN_NAMES
# every design the HLS backend supports, for project generation and csim
ALL_HLS = WITH_TOKENS + FORMB_CASES
ALL_HLS_IDS = WITH_TOKENS_IDS + FORMB_NAMES


def _load(hex_path, json_path, data_width, char_per_col):
    rows, cfg = pir.load_pir(hex_path, json_path, data_width, char_per_col)
    return rows, cfg, design.build(rows, cfg)


def _inline(text, data_width, max_width):
    rows = pir.parse_rows(text.strip().splitlines())
    cfg = pir.Config(data_width, max_width)
    return rows, cfg, design.build(rows, cfg)


def _assert_parity(rows, cfg, d, packets):
    tables = emit_hls.hls_tables(d)
    for packet in packets:
        assert hls_ref.evaluate(tables, packet) == golden.evaluate(rows, cfg, packet), (
            packet
        )


# ----- parity with golden


@pytest.mark.parametrize(
    "hex_path,json_path,data_width,char_per_col", SUPPORTED, ids=SUPPORTED_IDS
)
def test_parity(hex_path, json_path, data_width, char_per_col):
    rows, cfg, d = _load(hex_path, json_path, data_width, char_per_col)
    packets, _dropped = vectors.make_packets(d, 300, seed=3)
    assert packets
    _assert_parity(rows, cfg, d, packets)


def _not_implemented(_design):
    raise NotImplementedError("stand-in for a design the backend cannot handle")


# ----- edge cases (these also exercise zero-size padding)


def test_no_masks():
    rows, cfg, d = _inline("12xxxxxx 2'd1\n34xxxxxx 2'd2\n", 32, 32)
    assert emit_hls.hls_tables(d)["N_MASKS"] == 0
    _assert_parity(rows, cfg, d, [[0x12000000], [0x34000000], [0x56000000]])


def test_all_wildcard_row():
    rows, cfg, d = _inline("xxxxxxxx 2'd1\n", 32, 32)
    tables = emit_hls.hls_tables(d)
    assert tables["N_COLUMNS"] == 0 and tables["N_ROW_TERMS"] == 0
    _assert_parity(rows, cfg, d, [[0], [0xFFFFFFFF]])


def test_wildcard_fallback_row():
    rows, cfg, d = _inline("12xxxxxx 2'd1\nxxxxxxxx 2'd2\n", 32, 32)
    _assert_parity(rows, cfg, d, [[0x12000000], [0x34000000]])


def test_only_id_zero_rows():
    rows, cfg, d = _inline("12xxxxxx 2'd0\n", 32, 32)
    assert emit_hls.hls_tables(d)["N_OUTPUTS"] == 0
    _assert_parity(rows, cfg, d, [[0x12000000], [0]])


def test_short_and_long_packets():
    rows, cfg, d = _inline(
        "xxxxxxxx12xxxxxx 3'd1\n" + "x" * 8 + "34xxxxxx 3'd2\n", 32, 64
    )
    _assert_parity(rows, cfg, d, [[0], [0, 0x12000000], [0, 0x34000000, 0x12000000]])


# ----- table shape


@pytest.mark.parametrize(
    "hex_path,json_path,data_width,char_per_col", WITH_TOKENS, ids=WITH_TOKENS_IDS
)
def test_table_shapes(hex_path, json_path, data_width, char_per_col):
    tables = emit_hls.hls_tables(
        _load(hex_path, json_path, data_width, char_per_col)[2]
    )

    lengths = {
        "CMP_J": "N_NIBBLE_COMPARATORS",
        "CMP_V": "N_NIBBLE_COMPARATORS",
        "ALL_SEGMENT_TERMS": "N_SEGMENT_TERMS",
        "SEGMENT_IDS": "N_SEGMENTS",
        "COLUMN_FLIT_INDICES": "N_COLUMNS",
        "COLUMN_PSID_WIDTHS": "N_COLUMNS",
        "COLUMN_IS_ONEHOT": "N_COLUMNS",
        "COLUMN_PSID_OFFSETS": "N_COLUMNS",
        "ROW_GROUPS": "N_ROWS",
        "ROW_TERM_COLUMNS": "N_ROW_TERMS",
        "ROW_TERM_SEGMENT_IDS": "N_ROW_TERMS",
        "ROW_MASK_INDICES": "N_MASKS",
        "GROUP_IDS": "N_OUTPUTS",
    }
    for array, count in lengths.items():
        assert len(tables[array]) == tables[count], array

    # offset arrays: count + 1 entries, non-decreasing, ending at the total they index into
    offsets = {
        "SEGMENT_TERM_OFFSETS": ("N_SEGMENTS", "N_SEGMENT_TERMS"),
        "COLUMN_SEGMENT_OFFSETS": ("N_COLUMNS", "N_SEGMENTS"),
        "ROW_TERM_OFFSETS": ("N_ROWS", "N_ROW_TERMS"),
        "ROW_MASK_OFFSETS": ("N_ROWS", "N_MASKS"),
    }
    for array, (count, total) in offsets.items():
        values = tables[array]
        assert len(values) == tables[count] + 1, array
        assert values[0] == 0 and values[-1] == tables[total], array
        assert all(a <= b for a, b in itertools.pairwise(values)), array

    # a row is only ever masked by an earlier row
    for row in range(tables["N_ROWS"]):
        start, end = (
            tables["ROW_MASK_OFFSETS"][row],
            tables["ROW_MASK_OFFSETS"][row + 1],
        )
        assert all(mask_row < row for mask_row in tables["ROW_MASK_INDICES"][start:end])

    assert sum(tables["COLUMN_PSID_WIDTHS"]) == tables["N_PID_BITS"]


# ----- header compiles (stub ap_int.h; the real one needs Vitis, Phase 2)

HAVE_GXX = bool(shutil.which("g++"))

HEADER_CASES = [
    (
        "full_parser",
        lambda: _load(
            os.path.join(DATA, "full_parser_ids.hex"),
            os.path.join(DATA, "full_parser.json"),
            None,
            None,
        ),
    ),
    ("all_wildcard", lambda: _inline("xxxxxxxx 2'd1\n", 32, 32)),
    ("only_id_zero", lambda: _inline("12xxxxxx 2'd0\n", 32, 32)),
] + [
    (name, lambda case=case: _load(*case))
    for name, case in zip(TOKEN_NAMES + FORMB_NAMES, TOKEN_CASES + FORMB_CASES)
]


@pytest.mark.skipif(not HAVE_GXX, reason="g++ missing")
@pytest.mark.parametrize(
    "name,make_design", HEADER_CASES, ids=[name for name, _make in HEADER_CASES]
)
def test_header_compiles(tmp_path, name, make_design):
    (tmp_path / "ap_int.h").write_text("template <int W> struct ap_uint {};\n")
    header = tmp_path / "ptp_design.h"
    emit_hls.emit_hls_header(make_design()[2], str(header))

    result = subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-fsyntax-only",
            "-pedantic-errors",
            "-Wno-pragma-once-outside-header",
            f"-I{tmp_path}",
            "-x",
            "c++",
            str(header),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


# ----- Phase 4a: token comparators and ports (no Vitis needed)


def _token_design(name):
    return _load(*TOKEN_CASES[TOKEN_NAMES.index(name)])


@pytest.mark.parametrize("name", TOKEN_NAMES)
def test_token_tables(name):
    _rows, _cfg, d = _token_design(name)
    tables = emit_hls.hls_tables(d)
    assert tables["TOKENS"] == list(d.tok_comps)
    assert tables["N_TOKEN_COMPARATORS"] == len(d.tok_comps) > 0
    # token terms index past the nibble comparators, into the shared comparator vector
    token_terms = [
        term
        for term in tables["ALL_SEGMENT_TERMS"]
        if term >= tables["N_NIBBLE_COMPARATORS"]
    ]
    assert token_terms
    assert all(term < tables["N_COMPARATORS"] for term in tables["ALL_SEGMENT_TERMS"])


@pytest.mark.parametrize("seed", [0, 1, 2, 3])
@pytest.mark.parametrize("name", TOKEN_NAMES)
def test_token_parity(name, seed):
    rows, cfg, d = _token_design(name)
    tables = emit_hls.hls_tables(d)
    ports = vectors.choose_ports(d, seed)
    packets, _dropped = vectors.make_packets(d, 300, seed, ports)
    assert packets
    for packet in packets:
        assert hls_ref.evaluate(tables, packet, ports) == golden.evaluate(
            rows, cfg, packet, ports
        ), packet


def test_token_parity_follows_ports():
    # guards test_token_parity: ports must change some results, or ignoring them would pass
    rows, cfg, d = _token_design("tok_port")
    tables = emit_hls.hls_tables(d)
    ports_a, ports_b = vectors.choose_ports(d, 0), vectors.choose_ports(d, 1)
    packets, _dropped = vectors.make_packets(d, 300, 0, ports_a)
    differing = [
        packet
        for packet in packets
        if golden.evaluate(rows, cfg, packet, ports_a)
        != golden.evaluate(rows, cfg, packet, ports_b)
    ]
    assert differing
    for packet in differing:
        assert hls_ref.evaluate(tables, packet, ports_b) == golden.evaluate(
            rows, cfg, packet, ports_b
        )


def test_tokens_not_in_header(tmp_path):
    header = tmp_path / "ptp_design.h"
    emit_hls.emit_hls_header(_token_design("tok_const")[2], str(header))
    assert "TOKENS" not in header.read_text().replace("N_TOKEN_COMPARATORS", "")


@pytest.mark.parametrize(
    "name,has_ports",
    [("tok_const", 0), ("tok_port", 1), ("full_parser", 0)],
)
def test_has_ports_define(tmp_path, name, has_ports):
    make_design = dict(HEADER_CASES)[name]
    header = tmp_path / "ptp_design.h"
    emit_hls.emit_hls_header(make_design()[2], str(header))
    assert f"#define PTP_HAS_PORTS {has_ports}" in header.read_text()


def test_tokens_header_declares_ports(tmp_path):
    _rows, _cfg, d = _token_design("tok_port")
    path = tmp_path / "ptp_tokens.h"
    emit_hls.emit_tokens_header(d, str(path))
    text = path.read_text()
    assert "struct ports_t" in text
    assert "token_bits(" in text
    for port_name, _width in emit_hls._used_ports(d):
        assert port_name in text, port_name


# Functional ap_uint for W <= 64: enough to run token_bits() and build ports_t under g++.
AP_UINT_STUB = r"""
#pragma once
#include <cstdint>
#include <string>
#include <type_traits>
template <int W> struct ap_uint {
  static_assert(W >= 1 && W <= 64, "stub supports 1..64 bits");
  static constexpr uint64_t mask_of(int width) {
    return width >= 64 ? ~0ULL : ((1ULL << width) - 1);
  }
  uint64_t value = 0;
  constexpr ap_uint() {}
  template <typename T, typename = std::enable_if_t<std::is_integral_v<T>>>
  constexpr ap_uint(T x) : value(static_cast<uint64_t>(x) & mask_of(W)) {}
  template <int W2>
  constexpr ap_uint(const ap_uint<W2> &other) : value(other.value & mask_of(W)) {}
  ap_uint(const char *text, int radix)
      : value(std::stoull(text, nullptr, radix) & mask_of(W)) {}
  constexpr operator unsigned long long() const { return value; }
  constexpr ap_uint range(int high, int low) const {
    return ap_uint((value >> low) & mask_of(high - low + 1));
  }
  constexpr ap_uint operator()(int high, int low) const { return range(high, low); }
  struct bit_reference {
    ap_uint *word;
    int index;
    bit_reference &operator=(bool bit) {
      word->value = (word->value & ~(1ULL << index)) | (uint64_t(bit) << index);
      return *this;
    }
    operator bool() const { return (word->value >> index) & 1; }
  };
  bit_reference operator[](int index) { return {this, index}; }
  constexpr bool operator[](int index) const { return (value >> index) & 1; }
  template <typename T> ap_uint &operator|=(T x) { value = (value | uint64_t(x)) & mask_of(W); return *this; }
  template <typename T> ap_uint &operator&=(T x) { value &= uint64_t(x); return *this; }
};
"""

TOKEN_DRIVER = r"""
#include "ptp_design.h"
#include "ptp_tokens.h"
#include "tb_ports.h"
#include <cstdio>
int main() {
  unsigned long long flit;
  while (std::scanf("%llx", &flit) == 1) {
    unsigned long long bits = token_bits(ap_uint<DATA_WIDTH>(flit), TB_PORTS);
    std::printf("%llx\n", bits);
  }
  return 0;
}
"""


def _expected_token_bits(d, flit, ports):
    data_width = d.config.data_width
    bits = 0
    for index, (nibble_position, token) in enumerate(d.tok_comps):
        shift = data_width - 4 * nibble_position - token.bits
        value = (flit >> shift) & ((1 << token.bits) - 1)
        if token.matches(value, ports):
            bits |= 1 << index
    return bits


@pytest.mark.skipif(not HAVE_GXX, reason="g++ missing")
@pytest.mark.parametrize("seed", [0, 1])
@pytest.mark.parametrize("name", TOKEN_NAMES)
def test_token_bits_match_golden(tmp_path, name, seed):
    _rows, _cfg, d = _token_design(name)
    ports = vectors.choose_ports(d, seed)
    (tmp_path / "ap_int.h").write_text(AP_UINT_STUB)
    emit_hls.emit_hls_header(d, str(tmp_path / "ptp_design.h"))
    emit_hls.emit_tokens_header(d, str(tmp_path / "ptp_tokens.h"))
    emit_hls.emit_tb_ports_header(d, ports, str(tmp_path / "tb_ports.h"))
    (tmp_path / "driver.cpp").write_text(TOKEN_DRIVER)

    build = subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-Wno-unknown-pragmas",
            f"-I{tmp_path}",
            str(tmp_path / "driver.cpp"),
            "-o",
            str(tmp_path / "driver"),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert build.returncode == 0, build.stderr

    packets, _dropped = vectors.make_packets(d, 300, seed, ports)
    flits = [flit for packet in packets for flit in packet]
    result = subprocess.run(
        [str(tmp_path / "driver")],
        input="".join(f"{flit:x}\n" for flit in flits),
        check=True,
        capture_output=True,
        text=True,
    )
    got = [int(line, 16) for line in result.stdout.split()]
    expected = [_expected_token_bits(d, flit, ports) for flit in flits]
    assert len(got) == len(flits)
    # every comparator must be seen both true and false, or the comparison proves little
    for index in range(len(d.tok_comps)):
        assert {(bits >> index) & 1 for bits in expected} == {0, 1}, index
    mismatches = [
        (hex(flit), hex(want), hex(have))
        for flit, want, have in zip(flits, expected, got)
        if want != have
    ]
    assert not mismatches, mismatches[:10]


@pytest.mark.parametrize("name", TOKEN_NAMES)
def test_generate_hls_token_headers(tmp_path, name):
    hex_path, json_path, _data_width, _char_per_col = TOKEN_CASES[
        TOKEN_NAMES.index(name)
    ]
    _d, stats, _n_flits = run.generate(
        hex_path, json_path, str(tmp_path), packets=50, backend="hls"
    )
    tb_ports = (tmp_path / "tb_ports.h").read_text()
    assert "TB_PORTS" in tb_ports
    for port_name in stats["ports"]:
        assert port_name in tb_ports, port_name


@pytest.mark.parametrize(
    "hex_path,json_path,data_width,char_per_col", ALL_HLS, ids=ALL_HLS_IDS
)
def test_ports_hex(tmp_path, hex_path, json_path, data_width, char_per_col):
    # vec_ports.hex feeds the U280 host's s_axilite writes: "<width> <hex value>" per port,
    # in ports_t field order, and only for designs with port tokens
    _rows, _cfg, d = _load(hex_path, json_path, data_width, char_per_col)
    ports = vectors.choose_ports(d, 0)
    path = tmp_path / "vec_ports.hex"
    emit_hls.emit_ports_hex(d, ports, str(path))
    used_ports = emit_hls._used_ports(d)
    if not used_ports:
        assert not path.exists()
        return
    lines = path.read_text().splitlines()
    assert len(lines) == len(used_ports)
    for line, (port_name, width) in zip(lines, used_ports):
        width_text, value_text = line.split()[:2]
        assert int(width_text) == width, line
        value = int(value_text, 16)
        assert value == ports[port_name], line
        assert value < 1 << width, line


@pytest.mark.parametrize("name", ["tok_port", "formb_ports", "tok_const"])
def test_generate_hls_ports_hex(tmp_path, name):
    case = dict(zip(ALL_HLS_IDS, ALL_HLS))[name]
    d, stats, _n_flits = run.generate(
        case[0],
        case[1],
        str(tmp_path),
        case[2],
        packets=20,
        char_per_col=case[3],
        backend="hls",
    )
    path = tmp_path / "vec_ports.hex"
    assert path.exists() == bool(emit_hls._used_ports(d))
    if path.exists():
        values = [int(line.split()[1], 16) for line in path.read_text().splitlines()]
        assert values == [
            stats["ports"][port_name] for port_name, _w in emit_hls._used_ports(d)
        ]


# ----- Phase 4b: form B, field extraction (no Vitis needed)


def _formb_design(name):
    return _load(*_formb_case(name))


@pytest.mark.parametrize("seed", [0, 1, 2])
@pytest.mark.parametrize("name", FORMB_NAMES)
def test_formb_parity(name, seed):
    rows, cfg, d = _formb_design(name)
    tables = emit_hls.hls_tables(d)
    ports = vectors.choose_ports(d, seed)
    packets, _dropped = vectors.make_packets(d, 300, seed, ports)
    assert packets
    expected = [golden.evaluate(rows, cfg, packet, ports) for packet in packets]
    # guards the comparison: some packets must extract non-zero fields
    assert any(any(fields) for fields in expected)
    for packet, fields in zip(packets, expected):
        assert hls_ref.evaluate(tables, packet, ports) == fields, packet


def test_formb_parity_follows_window():
    # changing only extracted bits changes the result: hls_ref really reads the window
    rows, cfg, d = _formb_design("formb_cross")
    tables = emit_hls.hls_tables(d)
    packet = [0x12345678, 0x9ABCDEF0]
    fields = hls_ref.evaluate(tables, packet)
    assert fields == golden.evaluate(rows, cfg, packet)
    changed = [0x12345678 ^ 0xFF, 0x9ABCDEF0 ^ 0xFF000000]
    assert hls_ref.evaluate(tables, changed) == golden.evaluate(rows, cfg, changed)
    assert hls_ref.evaluate(tables, changed) != fields


@pytest.mark.parametrize("name", FORMB_NAMES)
def test_formb_tables(name):
    _rows, cfg, d = _formb_design(name)
    tables = emit_hls.hls_tables(d)
    order = golden.field_order(d.rows)

    assert tables["N_FIELDS"] == len(order)
    assert tables["FIELD_WIDTHS"] == [cfg.field_widths[field] for field in order]
    assert tables["RESULT_WIDTH"] == emit_hls.out_width(d)
    # packed like emit.pack_expected: first field at the LSB
    offsets = list(itertools.accumulate([0] + tables["FIELD_WIDTHS"][:-1]))
    assert tables["FIELD_OFFSETS"] == offsets

    extract_offsets = tables["GROUP_EXTRACT_OFFSETS"]
    assert len(extract_offsets) == tables["N_OUTPUTS"] + 1
    assert extract_offsets[0] == 0
    assert all(a <= b for a, b in itertools.pairwise(extract_offsets))
    n_extracts = extract_offsets[-1]
    for array in ("EXTRACT_FIELD", "EXTRACT_MSB", "EXTRACT_LSB"):
        assert len(tables[array]) == n_extracts, array

    # the extraction list reproduces every group's signature
    for group, signature in enumerate(d.groups):
        extracts = range(extract_offsets[group], extract_offsets[group + 1])
        rebuilt = {
            (
                order[tables["EXTRACT_FIELD"][extract]],
                tables["EXTRACT_MSB"][extract],
                tables["EXTRACT_LSB"][extract],
            )
            for extract in extracts
        }
        assert rebuilt == set(signature), group

    for extract in range(n_extracts):
        field = tables["EXTRACT_FIELD"][extract]
        msb, lsb = tables["EXTRACT_MSB"][extract], tables["EXTRACT_LSB"][extract]
        assert cfg.max_width > msb >= lsb >= 0
        assert msb - lsb + 1 <= tables["FIELD_WIDTHS"][field]

    # flits holding any extracted bit, as emit.emit_parser_top's `need`
    data_width, max_width = cfg.data_width, cfg.max_width
    needed = set()
    for signature in d.groups:
        for _field, msb, lsb in signature:
            needed.update(
                range(
                    (max_width - 1 - msb) // data_width,
                    (max_width - 1 - lsb) // data_width + 1,
                )
            )
    assert tables["FLIT_NEEDED"] == [
        flit in needed for flit in range(tables["N_FLITS"])
    ]


def test_formb_fixtures_cover_edge_cases():
    # each fixture exists for one property; keep them honest if they are edited
    _rows, cfg, d = _formb_design("formb_widths")
    narrow = [
        (field, msb, lsb)
        for signature in d.groups
        for field, msb, lsb in signature
        if msb - lsb + 1 < cfg.field_widths[field]
    ]
    assert narrow, "formb_widths: no zero-extended field"

    _rows, cfg, d = _formb_design("formb_cross")
    assert any(
        (cfg.max_width - 1 - msb) // cfg.data_width
        != (cfg.max_width - 1 - lsb) // cfg.data_width
        for signature in d.groups
        for _field, msb, lsb in signature
    ), "formb_cross: no field crosses a flit boundary"
    assert sum(len(masks) for masks in d.masks) > 0, "formb_cross: no priority mask"

    _rows, cfg, _d = _formb_design("formb_ragged")
    assert cfg.max_width % cfg.data_width != 0

    _rows, _cfg, d = _formb_design("formb_wide")
    assert emit_hls.out_width(d) > 64

    _rows, _cfg, d = _formb_design("formb_ports")
    assert emit_hls._used_ports(d)


def test_form_a_result_width():
    tables = emit_hls.hls_tables(_token_design("tok_const")[2])
    assert tables["RESULT_WIDTH"] == tables["ID_WIDTH"]


@pytest.mark.parametrize(
    "name,form_b", [("full_parser", 0), ("tok_const", 0), ("tok_formb", 1)]
)
def test_form_define(tmp_path, name, form_b):
    make_design = dict(HEADER_CASES)[name]
    header = tmp_path / "ptp_design.h"
    emit_hls.emit_hls_header(make_design()[2], str(header))
    assert f"#define PTP_FORM_B {form_b}" in header.read_text()


@pytest.mark.parametrize("name", FORMB_NAMES)
def test_formb_header_declares_tables(tmp_path, name):
    header = tmp_path / "ptp_design.h"
    emit_hls.emit_hls_header(_formb_design(name)[2], str(header))
    text = header.read_text()
    for symbol in (
        "RESULT_WIDTH",
        "N_FIELDS",
        "FIELD_WIDTHS",
        "FIELD_OFFSETS",
        "GROUP_EXTRACT_OFFSETS",
        "EXTRACT_FIELD",
        "EXTRACT_MSB",
        "EXTRACT_LSB",
        "FLIT_NEEDED",
    ):
        assert symbol in text, symbol


def test_formb_vectors_match_result_width(tmp_path):
    # tb.cpp reads vec_exp.hex as ap_uint<RESULT_WIDTH>; wide results must not be truncated
    hex_path, json_path, _data_width, _char_per_col = _formb_case("formb_wide")
    d, _stats, _n_flits = run.generate(
        hex_path, json_path, str(tmp_path), packets=50, backend="hls"
    )
    width = emit_hls.hls_tables(d)["RESULT_WIDTH"]
    lines = (tmp_path / "vec_exp.hex").read_text().split()
    assert lines
    assert all(len(line) == (width + 3) // 4 for line in lines)
    assert max(int(line, 16) for line in lines).bit_length() > 64


# ----- Phase 2: project generation (no Vitis needed)

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EXAMPLE_HEX = os.path.join(REPO, "examples", "02_pir_to_rtl", "headers.pir")
EXAMPLE_JSON = os.path.join(REPO, "examples", "02_pir_to_rtl", "headers.json")

PROJECT_FILES = [
    "ptp_design.h",
    "ptp_tokens.h",
    "tb_ports.h",
    "kernel.h",
    "parser_top.cpp",
    "tb.cpp",
    "run_hls.tcl",
    "vec_flits.hex",
    "vec_ctrl.hex",
    "vec_exp.hex",
    "hls_config.cfg",
]


def _braces_balanced(text):
    depth = 0
    for character in text:
        if character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
        if depth < 0:
            return False
    return depth == 0


@pytest.mark.parametrize(
    "hex_path,json_path,data_width,char_per_col", ALL_HLS, ids=ALL_HLS_IDS
)
def test_generate_hls(tmp_path, hex_path, json_path, data_width, char_per_col):
    _d, stats, _n_flits = run.generate(
        hex_path,
        json_path,
        str(tmp_path),
        data_width,
        packets=200,
        char_per_col=char_per_col,
        backend="hls",
    )
    assert stats["model_mismatches"] == 0
    assert stats["hls_mismatches"] == 0
    for name in PROJECT_FILES:
        assert (tmp_path / name).is_file(), name
    assert not (tmp_path / "parser.sv").exists()


def test_generate_hls_unsupported_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(emit_hls, "hls_tables", _not_implemented)
    hex_path, json_path, data_width, _char_per_col = ALL[0]
    with pytest.raises(NotImplementedError):
        run.generate(hex_path, json_path, str(tmp_path), data_width, backend="hls")
    assert list(tmp_path.iterdir()) == []


def test_generate_unknown_backend(tmp_path):
    hex_path, json_path, data_width, _char_per_col = ALL[0]
    with pytest.raises(ValueError):
        run.generate(hex_path, json_path, str(tmp_path), data_width, backend="verilog")


@pytest.mark.parametrize("or_encode", [False, True])
def test_run_tcl(tmp_path, or_encode):
    hex_path, json_path, data_width, char_per_col = ALL[0]
    run.generate(
        hex_path,
        json_path,
        str(tmp_path),
        data_width,
        packets=20,
        char_per_col=char_per_col,
        or_encode=or_encode,
        backend="hls",
        part="xcvu9p-flga2104-2-i",
        clock=2.5,
    )
    script = (tmp_path / "run_hls.tcl").read_text()
    assert _braces_balanced(script)
    assert script.count(f"-DPTP_OR_ENCODE={int(or_encode)}") == 2
    assert "set_part {xcvu9p-flga2104-2-i}" in script
    assert "create_clock -period 2.5 " in script
    assert "set_top parser_top" in script
    assert "if {[info exists ::env(PTP_STEP)]} { set step $::env(PTP_STEP) }" in script


# ----- Phase 2: CLI and runner plumbing, with a fake vitis-run


def _fake_vitis_run(tmp_path, monkeypatch, output, exit_code):
    script = tmp_path / "fake-vitis-run"
    script.write_text(
        "#!/bin/sh\n"
        'echo "args: $*"\n'
        'echo "step: $PTP_STEP"\n'
        f"printf '%s\\n' '{output}'\n"
        f"exit {exit_code}\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(hls_run, "VITIS_RUN", str(script))


@pytest.mark.parametrize(
    "output,exit_code,passed,mismatches",
    [
        ("PASS", 0, True, 0),
        ("PASS", 1, False, 0),
        ("FAIL: 3 mismatches", 1, False, 3),
        ("MISMATCH on packet 0", 1, False, 1),
        ("no summary line", 0, False, 0),
    ],
)
def test_run_parses_log(tmp_path, monkeypatch, output, exit_code, passed, mismatches):
    _fake_vitis_run(tmp_path, monkeypatch, output, exit_code)
    result = hls_run.run(str(tmp_path), "synth")
    assert result[:2] == (passed, mismatches)
    log = result[3]
    assert "args: --mode hls --tcl run_hls.tcl" in log
    assert "step: synth" in log


def test_run_rejects_unknown_step(tmp_path):
    with pytest.raises(ValueError):
        hls_run.run(str(tmp_path), "bitstream")


def test_run_without_vitis(tmp_path, monkeypatch):
    monkeypatch.setattr(hls_run, "VITIS_RUN", "ptp-no-such-vitis-run")
    assert hls_run.run(str(tmp_path))[0] is None


def _cli(tmp_path, *extra):
    hex_path, json_path, _data_width, _char_per_col = SUPPORTED[0]
    return run.main(
        [
            hex_path,
            json_path,
            "-o",
            str(tmp_path / "out"),
            "--packets",
            "50",
            "--backend",
            "hls",
            *extra,
        ]
    )


def test_cli_hls(tmp_path, capsys):
    assert _cli(tmp_path, "--part", "xcvu9p-flga2104-2-i", "--clock", "4") == 0
    assert "hls_mismatches=0" in capsys.readouterr().out
    script = (tmp_path / "out" / "run_hls.tcl").read_text()
    assert "set_part {xcvu9p-flga2104-2-i}" in script
    assert "create_clock -period 4.0 " in script


def test_cli_hls_unsupported(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(emit_hls, "hls_tables", _not_implemented)
    assert _cli(tmp_path) == 38
    assert "HLS ERROR" in capsys.readouterr().out


def test_cli_hls_sim_skipped(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(hls_run, "VITIS_RUN", "ptp-no-such-vitis-run")
    assert _cli(tmp_path, "--sim") == 0
    assert "SIM SKIPPED" in capsys.readouterr().out


def test_cli_hls_sim_pass(tmp_path, monkeypatch, capsys):
    _fake_vitis_run(tmp_path, monkeypatch, "PASS", 0)
    assert _cli(tmp_path, "--sim") == 0
    assert "SIM PASS mismatches=0 build=n/a" in capsys.readouterr().out


def test_cli_hls_sim_fail(tmp_path, monkeypatch, capsys):
    _fake_vitis_run(tmp_path, monkeypatch, "FAIL: 2 mismatches", 1)
    assert _cli(tmp_path, "--sim", "--hls-run", "cosim") == 1
    out = capsys.readouterr().out
    assert "SIM FAIL mismatches=2 build=n/a" in out
    # the failing log is echoed, which shows the step reached the runner
    assert "step: cosim" in out


# ----- Phase 2: C simulation (needs vitis-run; select with `-m hls`)

HAVE_VITIS = bool(shutil.which(hls_run.VITIS_RUN))
CSIM_CASES = ALL_HLS + [(EXAMPLE_HEX, EXAMPLE_JSON, None, None)]
CSIM_IDS = ALL_HLS_IDS + ["example_02"]


def _csim(outdir, hex_path, json_path, data_width, char_per_col, or_encode=False):
    _d, stats, _n_flits = run.generate(
        hex_path,
        json_path,
        str(outdir),
        data_width,
        packets=300,
        char_per_col=char_per_col,
        or_encode=or_encode,
        backend="hls",
    )
    assert stats["hls_mismatches"] == 0
    return hls_run.run(str(outdir), "csim")


@pytest.mark.hls
@pytest.mark.skipif(not HAVE_VITIS, reason="vitis-run missing")
@pytest.mark.parametrize(
    "hex_path,json_path,data_width,char_per_col", CSIM_CASES, ids=CSIM_IDS
)
def test_csim(tmp_path, hex_path, json_path, data_width, char_per_col):
    passed, mismatches, _elapsed, log, _report = _csim(
        tmp_path, hex_path, json_path, data_width, char_per_col
    )
    assert passed and mismatches == 0, log[-3000:]


@pytest.mark.hls
@pytest.mark.skipif(not HAVE_VITIS, reason="vitis-run missing")
def test_csim_or_encode(tmp_path):
    passed, mismatches, _elapsed, log, _report = _csim(
        tmp_path, EXAMPLE_HEX, EXAMPLE_JSON, None, None, or_encode=True
    )
    assert passed and mismatches == 0, log[-3000:]


@pytest.mark.hls
@pytest.mark.skipif(not HAVE_VITIS, reason="vitis-run missing")
def test_csim_detects_bug(tmp_path):
    run.generate(EXAMPLE_HEX, EXAMPLE_JSON, str(tmp_path), packets=300, backend="hls")
    kernel = tmp_path / "kernel.h"
    source = kernel.read_text()
    correct = "out = GROUP_IDS[group_number];"
    assert correct in source
    kernel.write_text(source.replace(correct, "out = GROUP_IDS[group_number] + 1;"))
    passed, mismatches, _elapsed, _log, _report = hls_run.run(str(tmp_path), "csim")
    assert not passed and mismatches > 0


# ----- Phase 3: synthesis reports

REPORT_FIXTURE = os.path.join(DATA, "hls", "parser_top_csynth.xml")
CLASSIC_REPORT_DIR = os.path.join("hls_proj", "sol", "syn", "report")
COMPONENT_REPORT_DIR = os.path.join("parser_top", "hls", "syn", "report")


def _place_report(outdir, report_dir, name="parser_top_csynth.xml"):
    directory = os.path.join(str(outdir), report_dir)
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, name)
    shutil.copy(REPORT_FIXTURE, path)
    return path


def test_parse_report():
    stats = hls_report.parse_report(REPORT_FIXTURE)
    assert stats["version"] == "2023.2"
    assert stats["part"] == "xcu280-fsvh2892-2L-e"
    assert stats["top"] == "parser_top"
    assert stats["target_clock"] == 10.0
    assert stats["estimated_clock"] == 7.162
    assert stats["interval"] == 1
    assert (stats["latency_min"], stats["latency_max"]) == (3, 3)
    assert stats["pipeline_depth"] == 4
    assert stats["resources"] == {
        "LUT": 7064,
        "FF": 270,
        "BRAM_18K": 0,
        "URAM": 0,
        "DSP": 0,
    }
    assert stats["available"]["LUT"] == 1303680
    assert stats["protocols"]["parser_top"] == {"ap_ctrl_none"}
    assert stats["protocols"]["out_r"] == {"axis"}


def test_parse_report_missing_values(tmp_path):
    path = tmp_path / "csynth.xml"
    path.write_text(
        "<profile><PerformanceEstimates><SummaryOfOverallLatency>"
        "<Best-caseLatency>undef</Best-caseLatency><Worst-caseLatency>?</Worst-caseLatency>"
        "<Interval-max>2</Interval-max>"
        "</SummaryOfOverallLatency></PerformanceEstimates></profile>"
    )
    stats = hls_report.parse_report(str(path))
    assert stats["latency_min"] is None
    assert stats["latency_max"] is None
    # no PipelineInitiationInterval: falls back to Interval-max
    assert stats["interval"] == 2
    assert stats["estimated_clock"] is None
    assert stats["resources"]["LUT"] is None
    assert stats["protocols"] == {}
    hls_report.summary(stats)


@pytest.mark.parametrize(
    "report_dir",
    [CLASSIC_REPORT_DIR, COMPONENT_REPORT_DIR],
    ids=["classic", "component"],
)
def test_find_report_layouts(tmp_path, report_dir):
    path = _place_report(tmp_path, report_dir)
    # the per-module report of a sub-function must not be picked up
    _place_report(tmp_path, report_dir, "compare_csynth.xml")
    assert hls_report.find_report(str(tmp_path)) == path


def test_find_report_fallback_and_newest(tmp_path):
    fallback = _place_report(tmp_path, CLASSIC_REPORT_DIR, "csynth.xml")
    assert hls_report.find_report(str(tmp_path)) == fallback
    older = _place_report(tmp_path, CLASSIC_REPORT_DIR)
    newer = _place_report(tmp_path, COMPONENT_REPORT_DIR)
    os.utime(older, (1, 1))
    assert hls_report.find_report(str(tmp_path)) == newer


def test_report_none_without_synthesis(tmp_path):
    assert hls_report.find_report(str(tmp_path)) is None
    assert hls_report.report(str(tmp_path)) is None


def test_summary():
    line = hls_report.summary(hls_report.parse_report(REPORT_FIXTURE))
    assert line.startswith("SYNTH II=1 latency=3-3 clock=7.162/10.0ns LUT=7064 FF=270")
    assert line.endswith("interfaces=ap_ctrl_none,axis")


def _fake_vitis_synth(tmp_path, monkeypatch):
    """Fake vitis-run that passes and, past csim, leaves the fixture report behind."""
    script = tmp_path / "fake-vitis-run"
    report_dir = os.path.join(".", CLASSIC_REPORT_DIR)
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$PTP_STEP" != csim ]; then\n'
        f"  mkdir -p {report_dir}\n"
        f"  cp {REPORT_FIXTURE} {report_dir}/\n"
        "fi\n"
        "echo PASS\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(hls_run, "VITIS_RUN", str(script))


@pytest.mark.parametrize(
    "step,has_report",
    [("csim", False), ("synth", True), ("cosim", True)],
)
def test_run_returns_report(tmp_path, monkeypatch, step, has_report):
    _fake_vitis_synth(tmp_path, monkeypatch)
    outdir = tmp_path / "out"
    outdir.mkdir()
    passed, _mismatches, _elapsed, _log, report = hls_run.run(str(outdir), step)
    assert passed
    assert (report is not None) == has_report
    if has_report:
        assert report["interval"] == 1


def test_cli_hls_synth_summary(tmp_path, monkeypatch, capsys):
    _fake_vitis_synth(tmp_path, monkeypatch)
    assert _cli(tmp_path, "--sim", "--hls-run", "synth") == 0
    assert "SYNTH II=1 " in capsys.readouterr().out


def test_cli_hls_csim_no_summary(tmp_path, monkeypatch, capsys):
    _fake_vitis_synth(tmp_path, monkeypatch)
    assert _cli(tmp_path, "--sim") == 0
    assert "SYNTH" not in capsys.readouterr().out


@pytest.mark.hls
@pytest.mark.skipif(not HAVE_VITIS, reason="vitis-run missing")
def test_csynth(tmp_path):
    clock = 4.0
    run.generate(
        EXAMPLE_HEX,
        EXAMPLE_JSON,
        str(tmp_path),
        packets=300,
        backend="hls",
        clock=clock,
    )
    passed, mismatches, _elapsed, log, report = hls_run.run(str(tmp_path), "synth")
    assert passed and mismatches == 0, log[-3000:]
    assert report is not None, "no csynth report found"
    assert report["target_clock"] == clock
    assert report["interval"] == 1
    assert report["estimated_clock"] <= clock
    assert report["protocols"]["parser_top"] == {"ap_ctrl_none"}
    stream_protocols = [
        protocols
        for port_object, protocols in report["protocols"].items()
        if port_object != "parser_top"
    ]
    assert stream_protocols
    assert all(protocols == {"axis"} for protocols in stream_protocols)
    assert report["resources"]["LUT"] > 0


# ----- Phase 3: directives (--hls-opts)

ALL_OPTIONS = "ii=2,pipeline_style=flp,latency=3,inline=off,balance=off,reset=state,uncertainty=0.5"


def test_parse_options():
    assert hls_run.parse_options("") == {}
    assert hls_run.parse_options(ALL_OPTIONS) == {
        "ii": 2,
        "pipeline_style": "flp",
        "latency": 3,
        "inline": "off",
        "balance": "off",
        "reset": "state",
        "uncertainty": 0.5,
    }
    assert hls_run.parse_options(" ii=1 , ,balance=on") == {"ii": 1, "balance": "on"}


@pytest.mark.parametrize(
    "text",
    [
        "ii=0",
        "ii=-1",
        "latency=x",
        "ii",
        "unknown=1",
        "pipeline_style=fast",
        "inline=on",
        "balance=maybe",
        "reset=some",
        "uncertainty=a",
    ],
)
def test_parse_options_rejects(text):
    with pytest.raises(ValueError):
        hls_run.parse_options(text)


def test_directives_empty():
    assert hls_run.directives({}) == ([], [])


def test_directives_tcl_and_cfg_agree():
    tcl_lines, cfg_lines = hls_run.directives(hls_run.parse_options(ALL_OPTIONS))
    assert len(tcl_lines) == len(cfg_lines)
    assert tcl_lines[0] == "set_directive_pipeline -II 2 -style flp parser_top"
    assert cfg_lines[0] == "syn.directive.pipeline=parser_top II=2 style=flp"
    assert "set_directive_latency -max 3 parser_top" in tcl_lines
    assert "syn.directive.latency=parser_top max=3" in cfg_lines
    for function in hls_run.STAGE_FUNCTIONS:
        assert f"set_directive_inline -off {function}" in tcl_lines
        assert f"syn.directive.inline={function} off" in cfg_lines
    assert "set_directive_expression_balance -off parser_top" in tcl_lines
    assert "syn.directive.expression_balance=parser_top off" in cfg_lines
    assert "config_rtl -reset state" in tcl_lines
    assert "syn.rtl.reset=state" in cfg_lines
    assert "set_clock_uncertainty 0.5" in tcl_lines
    assert "clock_uncertainty=0.5" in cfg_lines


def test_directives_balance_on():
    tcl_lines, cfg_lines = hls_run.directives({"balance": "on"})
    assert tcl_lines == ["set_directive_expression_balance parser_top"]
    assert cfg_lines == ["syn.directive.expression_balance=parser_top"]


def _cfg_lines(path):
    return path.read_text().splitlines()


def test_project_directives(tmp_path):
    run.generate(
        EXAMPLE_HEX,
        EXAMPLE_JSON,
        str(tmp_path),
        packets=50,
        backend="hls",
        hls_options="ii=2,reset=none",
    )
    script = (tmp_path / "run_hls.tcl").read_text()
    assert "source directives.tcl" in script
    # directives must follow create_clock (set_clock_uncertainty needs the clock)
    assert script.index("create_clock") < script.index("source directives.tcl")
    assert (tmp_path / "directives.tcl").read_text().splitlines() == [
        "set_directive_pipeline -II 2 parser_top",
        "config_rtl -reset none",
    ]
    cfg = _cfg_lines(tmp_path / "hls_config.cfg")
    assert cfg[-2:] == ["syn.directive.pipeline=parser_top II=2", "syn.rtl.reset=none"]
    assert all(line == line.lstrip() for line in cfg)


def test_project_no_directives(tmp_path):
    run.generate(EXAMPLE_HEX, EXAMPLE_JSON, str(tmp_path), packets=50, backend="hls")
    assert (tmp_path / "directives.tcl").read_text() == ""
    assert not any(
        line.startswith("syn.directive.")
        for line in _cfg_lines(tmp_path / "hls_config.cfg")
    )


def test_cli_hls_opts(tmp_path):
    assert _cli(tmp_path, "--hls-opts", "latency=4") == 0
    directives_tcl = (tmp_path / "out" / "directives.tcl").read_text()
    assert directives_tcl == "set_directive_latency -max 4 parser_top\n"


def test_cli_hls_opts_invalid_writes_nothing(tmp_path, capsys):
    assert _cli(tmp_path, "--hls-opts", "ii=0") == 3
    assert "ERROR: ii must be a positive integer" in capsys.readouterr().out
    assert not (tmp_path / "out" / "ptp_design.h").exists()
