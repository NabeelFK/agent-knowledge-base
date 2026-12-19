# Local intelligence setup

Importing and media processing work without any of these components. AKB does not install Ollama or PaddleOCR, pull models, change GPU drivers, or modify CUDA. Provision these components explicitly if you want to use them. Local Ollama is the default backend inside AKB's provider-independent intelligence router; see [Intelligence providers](providers.md) for hybrid routing, external authorization, and optional CLI/API provider details.

## Ollama

Install Ollama from its upstream distribution. Run it on loopback and pull a model with local weights using `ollama pull qwen3.5:4b`. To disable cloud features in the Ollama daemon, set `OLLAMA_NO_CLOUD=1` in its environment before starting it or use the documented server setting. AKB rejects remote endpoints, redirects, proxies, and Ollama model entries that report remote hosting or lack local weights. Trust the process serving the selected local port. [Ollama setup and cloud settings](https://docs.ollama.com/faq)

The starting model is Qwen3.5 4B with Q4_K_M, an 8192-token context, temperature 0.1, thinking disabled, and a 2048-token output limit. Other compatible local models can be configured. Keep-alive is zero by default so AKB releases Ollama's model between calls, leaving room for GPU OCR. A longer lifetime can improve throughput when GPU memory is sufficient. [Qwen3.5 model distribution](https://ollama.com/library/qwen3.5)

## PaddleOCR

Use a separate Python 3.12 environment for PaddleOCR 3.8.0 and either PaddlePaddle 3.3.1 CPU or its corresponding NVIDIA GPU build. Use the upstream installation instructions and the package index for your OS and CUDA build. Keep CPU and GPU packages in separate environments if you need both. AKB's automatic CPU fallback retries in the same configured interpreter. Switch `ocr.python` to the separate CPU environment if the GPU installation itself cannot import or run on CPU. [PaddleOCR documentation](https://www.paddleocr.ai/latest/en/version3.x/pipeline_usage/OCR.html) · [PaddlePaddle installation](https://www.paddlepaddle.org.cn/install/quick)

For a compatible Windows CPU environment, run these commands explicitly.

```powershell
py -3.12 -m venv .venv-ocr
.\.venv-ocr\Scripts\python.exe -m pip install paddleocr==3.8.0 paddlepaddle==3.3.1
```

On POSIX use `python3.12 -m venv .venv-ocr` and `.venv-ocr/bin/python`, and choose the upstream package build for your platform.

Provision `PP-OCRv6_medium_det` and `PP-OCRv6_medium_rec` explicitly using upstream model distributions. Provide their directories in `ocr.detection_dir` and `ocr.recognition_dir`, or place them under `<ocr.cache_dir>/official_models`. With no cache override the fallback is the existing `~/.paddlex/official_models` cache. AKB requires existing model files before initializing the worker and disables PaddleX model source connectivity checks. [PaddleOCR model and local directory reference](https://www.paddleocr.ai/latest/en/version3.x/pipeline_usage/OCR.html)

Enable `ocr.enabled`, set `ocr.python`, choose `cpu` or `gpu:0`, then run `akb doctor --require-intelligence`. The check verifies configured packages and local model files. A real OCR run also tests driver and device compatibility.

Keep `enable_mkldnn = false` for the validated Windows CPU setup. The tested CUDA 12.6 GPU package emitted a warning because it was compiled with cuDNN 9.9 and the installed package dependencies provided cuDNN 9.5. Inference succeeded in the original benchmark. The version mismatch remains unresolved. If GPU extraction fails, use CPU and budget more time or lower `ocr.max_frames`. Preserve large frames for small text where practical.

## Evidence and review

Each complete record has two layers. The synthesis, in `knowledge.json` under `synthesis`, is AKB's own account: a title, an overview, key takeaways, ways to apply them and tags. Every overview, takeaway and application names the evidence keys that support it, such as `transcript-1` or `visual-2`. A statement without valid keys is kept only as one of AKB's suggestions, which notes and agents label as not coming from the source. A statement based on a frame description is marked for review. The extractive layer keeps the exact source quotes with their offsets, and notes show it under Supporting evidence. Agents receive both layers.

When AKB downloads a Reel or TikTok video, the same yt-dlp request records the publisher's name, caption and hashtags. They fill a source that has none, such as a shared link, and never replace an export's values. Media downloaded by earlier versions gets them with one metadata request, without downloading the video again, the next time the source is processed with downloads allowed. Without hashtags, tags come from the matched topic and the synthesis.

Inspect `evidence.json`, `candidates.json`, and `knowledge.json` together in the private workspace. Candidates carry raw character offsets and, for reconstructed screen text, parent evidence IDs for boxes, confidence and timestamps. Unverified screen code is labeled for review. Confirmed caption artifacts and literal URLs are preserved independently of local-model synthesis. Source recommendations apply to the observed context. AKB records bio and comment/DM gates with their supporting quote and availability.

Relevance depends on the configured topics and a small local model. `topic.json` holds the detected subject and topic for each source. Irrelevant sources are recorded as finished, so check them before discarding any. Correct a wrong decision with `akb relevance`. [Relevance decisions](knowledge.md#correct-a-relevance-decision)

Uncertain and incomplete sources keep `review.json` instead of a published note. If the local model does not answer, the source is recorded as incomplete with the `routing_backend_failed` flag and the command exits with a failure code. Later batches skip review records unless `--retry-errors` is set. Retry a specific source with `akb extract --source-id <id> --no-download`. Finished synthesis chunks are reused when the input and model match. The optional `--write-note` flag publishes complete records and updates the generated part of their notes. Use `--reprocess` to run a finished source again. The earlier record is archived if the result differs.

`metrics.json` records stage wall time and checkpoint hits. When supplied by Ollama, it includes model load, prompt evaluation, and generation durations. Newly generated OCR checkpoints include worker startup and initialization measurements, per-frame inference and conversion, and CPU fallback attempts. Fresh media records include download, probing, frame extraction, audio, and Whisper durations.

## Performance

No full benchmark of fresh end-to-end processing is published yet. These reference figures come from one Windows 11 laptop with an 8 GB NVIDIA GPU, using the default Qwen3.5 4B model and PP-OCRv6 medium models. They are single measurements, so expect variation.

| Measurement | Result |
| --- | --- |
| Irrelevant caption, stopped after the relevance request | 3.4 s |
| Text generation | about 57 tokens/s at first, falling to about 19 during a sustained run |
| GPU OCR of three full-resolution frames | 20.4 s, including 15.5 s of import and engine startup |
| Source with every checkpoint reused | under 1 s |

To measure your own setup, use a new workspace so no checkpoints are reused, run `akb extract --limit 1 --source-id <id> --no-download`, and read `extractions/<source-id>/metrics.json`. Each stage records `seconds`, and checkpointed stages record `cache_hit`. Compare only runs with the same cache state. Run the same command again for the cached figure. Repeated OCR runs benefit from larger frame batches because startup is paid once.

## Known limitations

- **Relevance depends on a small local model.** On 24 synthetic captions written before the test and not used for tuning, the default scope kept all 12 technical captions and stopped 10 of 12 unrelated ones. Physical design subjects such as jewelry or hotel interiors can still pass. Use `akb relevance` to correct them.
- **Frame selection depends on recognized text.** Graphical screens with few labels can be missed, and a presenter shot with a large text overlay can be kept. It was reviewed by eye on six video sources. Without OCR, AKB follows picture changes instead, which cannot tell a demonstration from a cut between presenter shots.
- **Synthesis can misread its evidence.** Evidence keys show what a statement is based on, not that it is right. Compare important statements with the quotes beneath them.
- **Exact on-screen prompt capture is validated only with synthetic examples.**
- **The cuDNN version warning is unresolved.** See the PaddleOCR section above.
- **POSIX execution of local intelligence is unverified.** It has been run only on Windows. CI is configured to run the unit suite on Ubuntu and Windows.
- Code read by OCR always needs review, and multi-line code can stay split. Transcription errors are kept as spoken.

## Licenses

AKB does not bundle dependency binaries or model weights. Review each upstream license and redistribution condition before publishing a bundle. Ollama, PaddleOCR, PaddlePaddle, Qwen weights, FFmpeg builds, and Whisper weights each have separate upstream terms and attribution. [Ollama license](https://github.com/ollama/ollama/blob/main/LICENSE) · [PaddleOCR license](https://github.com/PaddlePaddle/PaddleOCR/blob/main/LICENSE) · [PaddlePaddle license](https://github.com/PaddlePaddle/Paddle/blob/develop/LICENSE) · [FFmpeg licensing](https://ffmpeg.org/legal.html) · [Whisper model repository](https://huggingface.co/ggerganov/whisper.cpp)
