# Frame-timing audit, December 1, 2026

**The faulty comparison affected one unpublished episode, 3rd Rock from the Sun S03E14.** Three searches stopped it because every sample appeared to miss the picture-quality floor. With the corrected comparison, each search would accept a projected **153.88 MB** copy scoring **88.64** against the approved minimum of **80**. No published file or Director decision needs to change.

## The episode that stopped

The three searches finished November 29 at 4:54 PM, 5:59 PM and 6:23 PM ET. Each tried the same six settings on the same original. For the audit, the test worker verified the original's SHA-256 against its saved identity and measured all six settings without a cache, at idle I/O and lowest CPU priority. Each setting sampled the same three 20-second windows under the saved live-action approval. The only change to the comparison was preserving the videos' timestamps as repeated film frames were removed.

| Encoder setting, in original search order | Original picture score, all three runs | Corrected picture score | Projected whole episode | Within approved size range? |
| ---: | ---: | ---: | ---: | :--- |
| 36 | 3.57 | 92.55 | 219.43 MB | No |
| 18 | 3.62 | 97.86 | 785.55 MB | No |
| 44 | 3.55 | 88.64 | 153.88 MB | Yes |
| 52 | 3.49 | 83.79 | 117.69 MB | No |
| 40 | 3.56 | 90.75 | 181.67 MB | Yes |
| 38 | 3.57 | 91.65 | 199.86 MB | No |

The allowed range was 152.99–182.28 MB. All six video projections remained under the source-size cap. Replaying the production size search with the historical scores reproduces each stop. With the new scores it tries setting 36, then accepts 44. Setting 40 also passes, confirming the [earlier diagnostic measurement](https://github.com/cbusillo/mediaforce/pull/1685). The replay produced samples only. The snapshot still shows the live job waiting. After the timing fix is running, the executing session can resume that single episode with **Try Again** if it is still unpublished and waiting under the same approval. Originals, backups and published files stayed in place.

## Decisions checked

| Title or decision | What the records show | Effect of the fix |
| --- | --- | --- |
| **Star Trek (1966) Remastered, Season 2** | All 26 originals were classified as progressive. The 15 published episodes have 30 stored search records without the affected filter. Their saved commands confirm no repeated-frame removal. Their picture scores span 87.43–93.30. The HEVC originals had whole-file size goals of 437.39–438.96 MB, including about 151 MB for everything other than video. The published copies average 439.07 MB and occupy 22.16% of those originals' total bytes. The other 11 were planned. | The comparison did not increase the published sizes. No redo. |
| **Summer Camp Island, Season 4** | Of 13 episodes, 10 have conflicting motion readings, two have inconclusive readings, and one has a resolved progressive reading. No episode has a stored size search. | The motion checker analyzes the original before the size search runs. The timing fix clears none of those 12 unresolved readings. |
| **Live-action and cartoon looks** | The accepted samples came from The Blacklist Season 10 and Futurama Season 4. Both explicitly record progressive pictures with no frame removal. | Both approvals stand. |
| **Median picture score of 87 for cartoons** | The original trial paired frames by index. The [animation sorter](../../../mediaforce/library/animation_probe.py) scores corresponding frames directly. Its 51 stored sort records are independent of the affected search. [Trial and Director decision](https://github.com/cbusillo/mediaforce/issues/1575#issuecomment-7222558476) | The rule and its results stand. |
| **Other originals with repeated film frames** | Sixteen more 3rd Rock from the Sun originals have motion readings recommending frame removal. None has a stored quality search or publication. | No failed comparison to repeat. |

## Coverage

The audit used a December 1 snapshot of the stored library. It followed the actual filter used for a comparison. An original's motion reading alone does not establish that a sample was ever encoded.

- **Searches and publication.** Checked 2,905 search observations, 10,332 file events, 1,395 staged-file commands and 1,425 publication events for 1,393 distinct files. The 32 repeat publication events predate the July introduction of frame removal. All 205 published commands without a motion tag also predate it. Fifteen size-failure observations omitted their filter, but each matching file event records the transform used for that exact attempt. All 15 specify no frame removal.
- **Samples and approvals.** Checked all 107 sample jobs, including failed and stopped jobs, 39 accepted title profiles, both shared looks, 79 saved learning notes and 27 approval-boundary observations. All 40 sample jobs without a recorded motion decision finished before the filter existed. Checked saved size decisions and motion overrides against the affected file. Its hold was automatic.
- **Plans and inventory.** Checked 217 run index records and all 75 surviving run files. Of the 142 absent files, 81 predate frame removal and all 61 later ones retain their complete list of item IDs in the index. None of those lists contains an original identified for repeated-frame removal in the stored motion evidence. The three matching search records and their three matching file events describe the same 18 historical measurements. These are the decisions recoverable from stored evidence.
