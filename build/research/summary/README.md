# Apple on-device summary check

These scripts measured how often Apple's on-device model fails to summarise a real transcript, and whether a smaller piece fixes the failure. They called the summary helper that the 0.2.x app bundles (`escuchito-summarize`), on chunks shaped the way `review.analyze` shaped them. They print counts, sizes and error categories only: never transcript text, titles, names or the model's output. Nothing left the Mac. The scripts are kept here as a record of what was run. Their outputs stay on the owner's Mac and are not committed.

## Scripts

| Script | Role |
|---|---|
| `apple_summary_probe.py` | Samples transcripts from the library with a fixed seed, sends one 4,500-character chunk from each to the helper, and tallies the outcomes by language. |
| `apple_summary_followup.py` | Rebuilds the same sample, checks that it is identical, and retries each failure: the same chunk again, shorter prefixes when the context window overflowed, and each half or `language=es` for a refusal or an unsupported language. |

## Where the inputs live

Nothing below is in the repository:

| Variable | Role |
|---|---|
| `RESEARCH_LIBRARY_DIR` | The folder of transcript `.md` files that was sampled. It was read only. |
| `RESEARCH_PROBE_DIR` | The probe's working folder. The outputs went to `results/apple-summary/` under it. |

The helper's path is the installed app's bundle, `/Applications/Escuchito.app`.
