#include "kernel.h"
#include "ptp_design.h"
#include <ap_axi_sdata.h>
#include <hls_stream.h>

#if PTP_FORM_B
ap_uint<MAX_WIDTH> latch_flit(ap_uint<MAX_WIDTH> window,
                              const ap_uint<DATA_WIDTH> &flit, int flit_index) {
  ap_uint<MAX_WIDTH> out = window;

  for (int t = 0; t < N_FLITS; t++) {
#pragma HLS unroll
    if (!FLIT_NEEDED[t])
      continue;
    int shift_t =
        DATA_WIDTH * (N_FLITS - 1 - t) - (DATA_WIDTH * N_FLITS - MAX_WIDTH);
    if (flit_index == t) {
      if (shift_t >= 0) {
        out.range(shift_t + DATA_WIDTH - 1, shift_t) = flit;
      } else {
        // partial last flit
        out.range(DATA_WIDTH + shift_t - 1, 0) =
            flit.range(DATA_WIDTH - 1, -shift_t);
      }
    }
  }
  return out;
}

#endif

// run on a per-flit basis.
#if PTP_HAS_PORTS
void parser_top(hls::stream<ap_axiu<DATA_WIDTH, 0, 0, 0>> &flits_in,
                hls::stream<ap_uint<RESULT_WIDTH>> &ids_out,
                const ports_t &ports)
#else
void parser_top(hls::stream<ap_axiu<DATA_WIDTH, 0, 0, 0>> &flits_in,
                hls::stream<ap_uint<RESULT_WIDTH>> &ids_out)
#endif

{
#pragma HLS INTERFACE mode = axis port = flits_in
#pragma HLS INTERFACE mode = axis port = ids_out
#if PTP_HAS_PORTS
#pragma HLS AGGREGATE variable = ports compact = bit
#pragma HLS INTERFACE mode = s_axilite port = ports
#endif
#pragma HLS INTERFACE mode = ap_ctrl_none port = return
#pragma HLS PIPELINE II = 1

  ap_axiu<DATA_WIDTH, 0, 0, 0> flit;

  // static, since we track these across flits
  static int flit_index = 0;
  static ap_uint<PID_W> pseudo_id = 0;

  flit = flits_in.read();
  bool last = flit.last;

#if PTP_FORM_B
  static ap_uint<MAX_WIDTH> window = 0;
  window = latch_flit(window, flit.data, flit_index);
#endif

#if PTP_HAS_PORTS
  ap_uint<CMP_W> comparator_bits = compare(flit.data, ports);
#else
  ap_uint<CMP_W> comparator_bits = compare(flit.data, {});
#endif
  ap_uint<SEG_W> segment_bits = segment_hits(comparator_bits);
  ap_uint<PID_W> captured = capture(pseudo_id, segment_bits, flit_index);
  if (last) {
    ap_uint<ROW_W> matched_rows = row_matches(captured);
    ap_uint<OUT_W> matched_group = winning_group(matched_rows);

#if PTP_FORM_B
    ids_out.write(group_to_result(matched_group, window));
    window = 0;
#else
    ap_uint<ID_WIDTH> group_id = group_to_id(matched_group);
    ids_out.write(group_id);
#endif
    pseudo_id = 0;
  } else {
    pseudo_id = captured;
  }
  flit_index = last ? 0 : (flit_index < N_FLITS ? flit_index + 1 : flit_index);
}
