#include "kernel.h"
#include "ptp_design.h"
#include <ap_axi_sdata.h>
#include <hls_stream.h>

// run on a per-flit basis.
#if PTP_HAS_PORTS
void parser_top(hls::stream<ap_axiu<DATA_WIDTH, 0, 0, 0>> &flits_in,
                hls::stream<ap_uint<ID_WIDTH>> &ids_out, const ports_t &ports)
#else
void parser_top(hls::stream<ap_axiu<DATA_WIDTH, 0, 0, 0>> &flits_in,
                hls::stream<ap_uint<ID_WIDTH>> &ids_out)
#endif

{
#pragma HLS INTERFACE mode = axis port = flits_in
#pragma HLS INTERFACE mode = axis port = ids_out
#if PTP_HAS_PORTS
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
    ap_uint<ID_WIDTH> group_id = group_to_id(matched_group);

    ids_out.write(group_id);
    pseudo_id = 0;
  } else {
    pseudo_id = captured;
  }
  flit_index = last ? 0 : (flit_index < N_FLITS ? flit_index + 1 : flit_index);
}
