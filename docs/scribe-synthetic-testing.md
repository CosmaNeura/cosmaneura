# Synthetic Scribe testing

## Provision the test account

Use a dedicated synthetic Core database named `cosmaneura_scribe_synthetic` and a dedicated Clerk test instance. Keep this database outside production reporting and analytics exports. Never point a production application at it. Use the existing staging QA environment setup, with `PYTHON_ENV=staging`, `QA_SYNTHETIC_ONLY=yes`, `AUTO_MIGRATE_ON_STARTUP=false`, `STRIPE_LIVE_MODE=false`, a test Stripe key, and the independently verified `QA_CLERK_KEY_SHA256`. Supply the target database URL, Clerk test key and `QA_SCRIBE_PASSWORD` through the environment. Keep credentials out of shell history.

From the repository root, run:

```sh
uv run python -m scripts.scribe_synthetic.seed --apply --database-host "$SYNTHETIC_DB_HOST"
```

The command creates one test identity and two labeled patients with existing visits. A rerun keeps their identifiers. An ownership conflict aborts the transaction. Rerun after correcting the target if the Clerk identity was created before a database failure. This command never runs during deployment or during the staging Speech check.

Run the offline guards with:

```sh
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 uv run python -m pytest --noconftest tests/offline/scribe_synthetic_seed_test.py
```

## Check staging Speech

With the staging Azure identity selected, run:

```sh
bash scripts/scribe_synthetic/test-staging-speech.sh
```

This standalone command runs the packaged provider smoke test. The protected staging candidate workflow runs the stricter desktop and iOS transcript checks below after it verifies the reviewed candidate. It starts the manual Container Apps job `scribe-staging-synthetic-stt` and waits for that execution. The pinned worker image verifies two bundled WAVs and their reference transcripts, calls Azure Speech over the staging private endpoint, and requires segments, positive duration and a word error rate of at most 25% per clip.

### Compare desktop and iOS source transcripts

Use Node 24 and npm 11.5.2 for the Scribe revision pinned in Core. From the repository root, choose a new private output directory and run:

```sh
bash scripts/scribe_synthetic/capture-clients.sh "$SYNTHETIC_AUDIO_DIR"
bash scripts/scribe_synthetic/test-staging-speech.sh "$SYNTHETIC_AUDIO_DIR"
```

The desktop test feeds short mixed PCM packets through the released desktop capture source. The iOS test drains a short microphone recording through its native microphone capture source. Both replace hardware input with pinned synthetic speech, require the emitted samples to match the input, and retain the actual emitted WAV. The staging execution accepts only those two exact WAV hashes and sends the adapter outputs to Azure Speech. It compares each returned normalized source transcript to the full corresponding reference. Case, punctuation, and the equivalent rendering “3 days” for “three days” are accepted. Added, missing, or substituted words fail the test. Run the Azure command from reviewed code on the protected staging runner. This test covers capture encoding, recognition and source normalization. The device checks below cover sign-in, recording controls, visit upload and transcript display.

## Check the production devices

Use the production (P) desktop build and the production iPhone build with the existing authorized synthetic account. Open a different unused synthetic visit on each. Start recording, read the supplied synthetic Alex Sample script, stop, and open Transcript within ten minutes. Stop immediately on any unspoken text. Record the exact on-screen error if the app cannot reach recording. A successful staging provider check alone gives no evidence about sign-in, audio capture, upload, or the transcript displayed on either device.

Read the following script on each device:

> This is a synthetic test recording for Cosmaneura. Today is Tuesday, the eighth of December. The patient is a fictional person named Alex Sample. Alex reports a mild headache for three days, rated four out of ten. Alex takes one blue test tablet each morning. No fever, no cough. The plan is to drink water, rest, and follow up in two weeks. End of test.

For each device record one result: `transcript matches`, `transcript wrong or empty`, or the exact on-screen message. Compare the original transcript, including negations and numbers, before making any edits.
