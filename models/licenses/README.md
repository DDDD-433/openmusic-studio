# License Snapshots

`models/registry.json` points to `models/licenses/<id>-<license>.txt`. Before shipping, replace these placeholders with the **full license text** from the exact checkpoint/commit you use.

## Files to create

| Registry ID | Suggested file | Source |
|---|---|---|
| `ace-step-1.5` | `ace-step-1.5-MIT.txt` | https://github.com/ace-step/ACE-Step-1.5/blob/main/LICENSE |
| `ace-step-1.5-xl` | `ace-step-1.5-xl-MIT.txt` | https://huggingface.co/ACE-Step/acestep-v15-xl-base |
| `heartmula-3b` | `heartmula-3b-Apache-2.0.txt` | https://github.com/HeartMuLa/heartlib |
| `diffrhythm-2` | `diffrhythm-2-Apache-2.0.txt` | https://huggingface.co/ASLP-lab/DiffRhythm2 |
| `stable-audio-3-medium` | `stable-audio-3-medium-community-license.txt` | https://stability.ai/license |
| `stable-audio-3-small` | `stable-audio-3-small-community-license.txt` | https://stability.ai/license |
| `yue2-3b` | `yue2-CC-BY-NC-4.0.txt` | https://github.com/multimodal-art-projection/YuE/blob/main/MODEL_LICENSE |
| `levo-2` | `levo-2-Tencent-academic.txt` | https://github.com/tencent-ailab/SongGeneration/blob/main/LICENSE |

## Rules

1. Pin the commit or checkpoint version in the registry.
2. Download the license text from that exact version, not `main`.
3. Store the text in this directory.
4. Hash it (`sha256`) and store the hash in the registry or a `licenses.json` manifest.
5. Re-audit when upgrading a model.
6. If the license text cannot be found, do not mark the model as approved. Stop and ask.

## Phase 0 placeholder policy

For Phase 0, it is acceptable to create placeholder files that contain:
- model name
- license name
- source URL
- "REPLACE WITH FULL LICENSE TEXT BEFORE SHIPPING"

The UI should read the file and display it; the placeholder must be visibly marked as incomplete.

All eight files currently contain marked placeholders. Placeholder files cannot be accepted as license text; replace and verify the exact upstream license before shipping.
