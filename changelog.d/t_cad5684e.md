kind: Changed
task: t_cad5684e

* video_gen(openai_compat): capabilities() is now per-model — LTX-2.5 and
  MiniMax-H3 advertise supports_audio (they mux native audio into the MP4 by
  default, media-serving-support-matrix.md addendum §2) so the video_generate
  tool routes the audio arg for them, every §2 shortlist family advertises
  supports_upscale (enable_upscaling is a general /v1/videos server field, §1),
  unknown models keep the silent base surface, and operators can correct any
  served id via video_gen.openai_compat.models.<id>.capabilities
* No client-side size/seconds/deadline caps were introduced — ruling Q5
  (media-serving.md §8) still binds the whole table
