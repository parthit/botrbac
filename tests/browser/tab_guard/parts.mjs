// The parts of run.mjs, in the order it runs them. Its own file so that all.mjs can start one
// run.mjs for each; run.mjs fails if this list and the parts it holds differ.
export const PART_NAMES = ["rules", "new-tabs", "service-worker", "ways-around", "webrtc", "taking", "breaks"];
