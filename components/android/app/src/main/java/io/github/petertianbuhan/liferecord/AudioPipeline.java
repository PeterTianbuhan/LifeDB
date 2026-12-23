package io.github.petertianbuhan.liferecord;

import android.annotation.SuppressLint;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;

import java.io.File;
import java.io.IOException;

/** A session writes one format. Finishing it seals even a short final stretch. */
final class AudioPipeline {
    interface Listener {
        void onSegment(File file, long startMs, long durationMs, AudioQuality quality);
        void onMicrophoneBlocked(boolean blocked);
        void onAudioError(String message);
    }

    private static final long MAX_SEGMENT_MS = 5 * 60_000L;
    private final File directory;
    private final Listener listener;
    final AudioQuality quality;
    private final Thread worker = new Thread(this::run, "liferecord-audio");
    private volatile boolean running;
    private AudioRecord recorder;

    AudioPipeline(File directory, Listener listener, AudioQuality quality) {
        if (quality == AudioQuality.OFF) throw new IllegalArgumentException();
        this.quality = quality;
        this.directory = directory;
        this.listener = listener;
    }

    void start() {
        running = true;
        worker.start();
    }

    void stop() {
        synchronized (this) {
            running = false;
            // Unblock the read now instead of recording until the next half-second boundary.
            if (recorder != null) {
                try { recorder.stop(); } catch (IllegalStateException ignored) {}
            }
        }
        try {
            worker.join(2500L);
        } catch (InterruptedException error) {
            Thread.currentThread().interrupt();
        }
    }

    @SuppressLint("MissingPermission") // RecorderService checks before it creates this worker.
    private synchronized boolean open() {
        if (!running) return false;
        int minimum = AudioRecord.getMinBufferSize(quality.sampleRate, AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT);
        if (minimum <= 0) return false;
        recorder = new AudioRecord.Builder()
                .setAudioSource(quality == AudioQuality.HIGH
                        ? MediaRecorder.AudioSource.MIC : MediaRecorder.AudioSource.VOICE_RECOGNITION)
                .setAudioFormat(new AudioFormat.Builder().setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                        .setSampleRate(quality.sampleRate).setChannelMask(AudioFormat.CHANNEL_IN_MONO).build())
                .setBufferSizeInBytes(Math.max(minimum, quality.sampleRate * 4))
                .build();
        if (recorder.getState() != AudioRecord.STATE_INITIALIZED) return false;
        recorder.startRecording();
        return recorder.getRecordingState() == AudioRecord.RECORDSTATE_RECORDING;
    }

    private void run() {
        AacSegmentWriter segment = null;
        try {
            if (!directory.isDirectory() && !directory.mkdirs()) throw new IOException("Audio directory");
            if (!open()) throw new IOException("Microphone unavailable");
            int rate = quality.sampleRate;
            short[] samples = new short[rate / 2];
            int silent = 0;
            boolean blocked = false;
            long start = 0;
            while (running) {
                int count = recorder.read(samples, 0, samples.length, AudioRecord.READ_BLOCKING);
                if (count <= 0) {
                    if (!running) break;
                    throw new IOException("AudioRecord.read " + count);
                }
                long end = System.currentTimeMillis();
                for (int i = 0; i < count; ++i) {
                    silent = samples[i] == 0 ? Math.min(silent + 1, rate * 10) : 0;
                }
                if (blocked != (silent >= rate * 10)) {
                    blocked = !blocked;
                    listener.onMicrophoneBlocked(blocked);
                }
                if (segment == null) {
                    start = end - count * 1000L / rate;
                    segment = new AacSegmentWriter(new File(directory, "a-" + start + ".aac"), quality);
                }
                segment.write(samples, 0, count);
                if (segment.durationMs() >= MAX_SEGMENT_MS) {
                    finish(segment, start);
                    segment = null;
                }
            }
            if (segment != null) finish(segment, start);
        } catch (IOException | RuntimeException error) {
            if (segment != null) segment.abandon();
            if (running) listener.onAudioError("录音中断，请检查麦克风或切换音质");
        } finally {
            synchronized (this) {
                if (recorder != null) {
                    recorder.release();
                    recorder = null;
                }
                running = false;
            }
        }
    }

    private void finish(AacSegmentWriter segment, long start) throws IOException {
        File file = segment.finish();
        if (file != null) listener.onSegment(file, start, segment.durationMs(), quality);
    }
}
