# Free Kaggle GPU I2V Worker Setup (₹0 Budget)

Run `tools/kaggle_i2v_worker.py` on a free Kaggle GPU Notebook to render real Image-to-Video clips for `night_series` without any paid API credits.

## 1. Notebook Settings
- **Accelerator**: GPU T4 x2 (or P100)
- **Internet**: ON
- **Persistence**: Files only (optional)

## 2. Kaggle Secrets (Add-ons -> Secrets)
- `GITHUB_PAT`: Fine-grained GitHub token with `Contents: Read`, `Releases: Read/Write`, `Actions: Write` on `itiswhatitis18/daily-science-bot`.
- `CF_ACCOUNT_ID` (optional): Cloudflare Workers AI account ID for free FLUX.1-schnell anchor frames.
- `CF_API_TOKEN` (optional): Cloudflare API token.

## 3. Run Commands
Copy `tools/kaggle_i2v_worker.py` into a Kaggle cell or clone the repo, then run:

Dry-run check (no large model downloads):
```bash
python tools/kaggle_i2v_worker.py --repo itiswhatitis18/daily-science-bot --dry-run --output-dir /tmp/i2v_test
```

Live GPU render + upload to GitHub Release + trigger Actions finish:
```bash
python tools/kaggle_i2v_worker.py --repo itiswhatitis18/daily-science-bot --backend auto --dispatch-workflow
```

## 4. Zero Paid Credits Reminder
- Total budget is **₹0.00**. Never attach a paid API key or paid video model.
- GitHub Releases (`i2v-ready-{item_id}`) store rendered MP4 clips outside the git repository to prevent repo bloat.
