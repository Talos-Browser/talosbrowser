# Talos benchmarks

Reproducible measurements behind the numbers quoted in the main README. Scripts live flat in this folder (their paths
are cited elsewhere); this index groups them by topic. Unless noted, each one runs against a **local** server on
`127.0.0.1` (free port) with synthetic data and a real Chromium, and needs no network and no credentials.

Run from the repository root with the project's Python (Playwright installed), e.g.
`python bench/<script>.py --help`. Most scripts print a table and some write JSON next to themselves.

## Agent and recipes ("compile once, replay many")

| Script | What it measures | Results |
|---|---|---|
| `portales_agente.py` | Nine synthetic read-only portals with known answers; the fixture for the agent benches (also used by tests). | n/a |
| `agente_receta.py` | `explore` then `record` end to end with a real LLM; replays the recorded recipe at zero tokens. Needs an LLM endpoint (see `llm_api.py`). | Not published (raw transcripts); rerun with your own endpoint |
| `agente_listas.py` | List/group fingerprinting on the "paginada" portal, no LLM; reads recipes recorded by `agente_receta.py` (so it needs your own recordings). | Not published |
| `enrutador.py`, `enrutador_datos.py` | Does an LLM pick the right recipe and parameters from 20 similar recipes and 101 requests? Needs an LLM endpoint. | Not published |
| `mutaciones.py` | DOM mutation bank: share of steps that survive each kind of page change, with and without self-healing. No network. | stdout |
| `mapa_sitio.py` | Does a site map (`talos.survey`) help `explore`? Three conditions over the nine portals. | Summaries in `llm_real/mapa_resumen_*.json` and `mapa_tokens*.json`; raw runs not published |
| `evidencia_reglas.py` | Compares grounding rules for LLM answers by replaying saved model answers. The saved answers (`llm_real/memo_*.json`) are not published, so a first run needs a model endpoint. | stdout |
| `llm_real.py`, `llm_real/Modelfile` | Extraction, grounding and prompt variants against a local OpenAI-compatible endpoint (for example Ollama). | `llm_real/resultado_extraccion.json`; the other runs are not published |
| `llm_api.py` | Shared client setup for the benches that call a hosted model. Keys are read from a `.env` you provide; none is stored. | n/a |

## Extraction and fast paths

| Script | What it measures |
|---|---|
| `techo_evita_navegador.py` | When Talos can skip the browser to read: SSR, SPA shells, embedded JSON, JSON-LD. |
| `techo_extraccion.py` | Extraction ceiling on a synthetic corpus with known answers (three modes). |
| `techo_grupo_un_evaluate.py` | Group extraction in one `evaluate` versus per element. |
| `techo_http.py` + `techo_server.py` | HTTP throughput of Talos' fetch against other clients, one library per process. |
| `paso_rapido.py` | Happy path of `resolve_selector` (cached selector, same fingerprint) in fewer round trips. |
| `render_predictor.py` | Per-route render predictor (`Config.render_predictor`). |
| `cache_inyectada.py`, `cache_tope.py` | Injected resource cache versus Chromium's own, and the disk cap. |

## Cost, memory and concurrency

| Script | What it measures | Results |
|---|---|---|
| `benchmark.py` | Wall-clock gain of the speed features, medians over several runs. | stdout |
| `perfil.py` | Where time goes and how much is Talos overhead rather than Chromium. | stdout |
| `costo_flags.py` | Per-run cost of `heal_frame` / `heal_fingerprint_lists` on versus off. | stdout |
| `perfil_sellado.py` | Cost of the sealed profile: size, seal/open time, a full session. | stdout |
| `livesession.py` | `LiveSession` throughput and behaviour. | stdout |
| `concurrencia_techo.py` | N processes x M threads on the same identities: kill mid-run, batches, heartbeat. | `resultados_concurrencia/` |
| `puente_async*.py`, `puente_driver_plugin.py` | The async bridge versus one sync Playwright and one persistent Chromium per thread. | `resultados_recursos/` |
| `recursos_*.py` | Browser-tree RAM (USS per process) under different launch arguments, recycling and drivers. | `resultados_recursos/` |
| `soak.py` | Long run hunting leaks (memory, threads, handles, Chromium processes, temp files, locks). | `soak_25min_resumen.json` |

## Where the memory figures come from

RAM of 8 threads x 8 identities, total USS (MB), median of 3 runs, in
`resultados_recursos/puente_async_ram_hoy_driver_shared_c8_shared_c4_shared_c2.json` (key `resumen`, field `total_uss`):

| `browser_model` | Key in the file | Total USS (MB) |
|---|---|---|
| `"persistent"` (one Chromium and one driver per thread) | `hoy` | 1635 |
| `"driver"` | `driver` | 985 |
| `"shared"`, 8 identities per Chromium | `shared_c8` | 626 |
| `"shared"`, 4 per Chromium (the default) | `shared_c4` | 679 |
| `"shared"`, 2 per Chromium | `shared_c2` | 779 |

The 679 MB versus 1635 MB quoted in the main README are the `shared_c4` and `hoy` rows. The other JSON files in
`resultados_recursos/` and `resultados_concurrencia/` are the raw output of the scripts above, kept so the runs can be
inspected; rerun the script (column Results) to regenerate them.

## API quality

`firmas_publicas.py` counts the public callables in `talos.__all__` with annotated parameters and return values
(`python bench/firmas_publicas.py`; covered by `tests/test_firmas_publicas.py`).

## Public-site benchmark (`publico/`)

An agent benchmark built on the public WebVoyager task set (Apache-2.0). The dataset is not in this repository:
`python bench/publico/bajar_datos.py` downloads it, verifying SHA-256, to `~/talos-bench-publico/datos` (override the
root with `TALOS_BENCH_PUBLICO`). Then `python -m bench.publico.piloto muestra|correr|juzgar|repro|informe`. Saved
runs are in `publico/resultados/`.

**Responsible use.** These tasks drive an LLM agent against third-party public websites that are not ours. Use it
read-only, respect each site's terms of service and `robots.txt`, keep a moderate pace, and stop if a site starts
blocking you. The harness already limits itself (at most three tasks at once, never two on the same site, a pause of
5 to 10 s between tasks on one site, a per-site brake after two consecutive blocks, no retries). It does not rotate IPs,
change fingerprints or solve challenges, and you should not add that. Run it only from a network and with LLM keys
you are entitled to use.

## Notes

- Tests import some fixtures from here (`portales_agente.py`, `agente_receta.py`, `publico/`), so keep those paths.
- Results are measurements from a Ryzen 9 9900X (Zen 5), 96 GB, Windows (some also in WSL Ubuntu), with other loads running on the machine: timings are indicative. Rerun before quoting them.
- Where a README figure comes from a run marked "Not published", only the aggregate is public; the raw transcripts stay out of the repository.
