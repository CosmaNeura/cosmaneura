// Bundle against the immutable Scribe revision selected by Core. Only the native
// microphone/driver is replaced. Both adapters run their normal frame and WAV logic.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { DesktopPcmCaptureSource } from "scribe/apps/desktop-companion/src/pcm-capture-source.ts";
import { IosNativeMicrophoneCaptureSource } from "scribe/apps/capture/src/native/ios-native-microphone-source.ts";
import { FakeIosNativePcmBridge } from "scribe/apps/capture/src/native/fake-ios-native-pcm-bridge.ts";

const capabilities = {
  protocol_version: "1.0",
  media: { media_type: "audio/wav", encoding: "pcm_s16le", channels: 1, sample_rate_hz: 16000 },
  target_chunk_duration_ms: 10000, max_envelope_bytes: 327680, max_chunks: 2,
  remaining_aggregate_plaintext_bytes: 655360, capture_lease_ttl_seconds: 900,
  reservation_window_seconds: 900, max_reservations_per_batch: 2, upload_concurrency: 1,
};

function pcm(wav) {
  assert.equal(wav.toString("ascii", 0, 4), "RIFF");
  assert.equal(wav.toString("ascii", 8, 12), "WAVE");
  for (let offset = 12; offset + 8 <= wav.length;) {
    const length = wav.readUInt32LE(offset + 4);
    assert.ok(offset + 8 + length <= wav.length);
    if (wav.toString("ascii", offset, offset + 4) === "data") {
      return wav.subarray(offset + 8, offset + 8 + length);
    }
    offset += 8 + length + (length % 2);
  }
  throw new Error("Missing WAV data");
}

async function desktop(input, options) {
  // The desktop driver supplies short mixed PCM packets with monotonically
  // increasing frame offsets, then a host-clock receipt on drain.
  let sink;
  let frames = 0;
  const start = { hostTimeNanoseconds: "1000000000", microphonePrerollNanoseconds: "0", systemPrerollNanoseconds: "0" };
  const driver = {
    async getAvailability() { return true; },
    start(_config, target) {
      sink = target;
      return { ready: Promise.resolve(start), activate() {}, async stop() {
        return { start, outputFrames: frames,
          endHostTimeNanoseconds: String(BigInt(start.hostTimeNanoseconds) + BigInt(frames) * 62500n),
          microphoneTailNanoseconds: "0", systemTailNanoseconds: "0" };
      } };
    },
  };
  const source = new DesktopPcmCaptureSource(driver, async () => {});
  assert.equal(source.channel, "mixed");
  await source.start(options);
  for (let offset = 0; offset < input.length; offset += 8192) {
    const packet = Uint8Array.from(input.subarray(offset, offset + 8192));
    await sink.onPcmPacket({ firstFrame: frames, pcmBytes: packet });
    frames += packet.byteLength / 2;
  }
  await source.stop();
}

async function mobile(input, options) {
  const bridge = new FakeIosNativePcmBridge();
  const source = new IosNativeMicrophoneCaptureSource(bridge);
  assert.equal(source.kind, "microphone");
  await source.start(options);
  // This short utterance drains in the same final partial packet as a short
  // recording stopped by the iOS native plug-in.
  bridge.setFinalPcmPacket({ sequenceNumber: 0, pcmBytes: Uint8Array.from(input) });
  await source.stop();
}

const [fixtureRoot, output] = process.argv.slice(2);
const cases = [
  [desktop, "sample-001", "8a168578a339d94bf7e87f73e56783df34b7886a2032101e0fab3162d512086e"],
  [mobile, "sample-002", "bc679381a7424ffc6a413043abfba67dad3229bf5fde3c15dc5b18c7948c3073"],
];
for (const [adapter, id, digest] of cases) {
  const clip = readFileSync(join(fixtureRoot, "audio", id + ".wav"));
  assert.equal(createHash("sha256").update(clip).digest("hex"), digest);
  const input = pcm(clip);
  const chunks = [];
  await adapter(input, { capabilities, onChunk: async ({ sequenceNumber, wavBytes }) => {
    assert.equal(sequenceNumber, chunks.length);
    chunks.push(Buffer.from(wavBytes));
  } });
  assert.equal(chunks.length, 1);
  assert.ok(pcm(chunks[0]).equals(input), adapter.name + " altered the synthetic speech");
  writeFileSync(join(output, adapter.name + ".wav"), chunks[0], { flag: "wx", mode: 0o600 });
  console.log(adapter.name + " capture adapter passed");
}
