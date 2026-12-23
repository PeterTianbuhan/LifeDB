package io.github.petertianbuhan.liferecord;

import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;

import java.io.BufferedOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.file.Files;

/**
 * Encodes one stretch of sound into an ADTS .aac file with the phone's AAC encoder.
 * Used only from the audio thread.
 */
final class AacSegmentWriter {
    private static final String MIME = MediaFormat.MIMETYPE_AUDIO_AAC;
    private final AudioQuality quality;
    private static final long TIMEOUT_US = 10_000L;

    private final File partFile;
    private final File finalFile;
    private final MediaCodec codec;
    private final OutputStream output;
    private final MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
    private boolean released;
    private long samplesQueued;
    private long bytesWritten;

    AacSegmentWriter(File finalFile, AudioQuality quality) throws IOException {
        if (quality == AudioQuality.OFF) throw new IllegalArgumentException();
        this.quality = quality;
        this.finalFile = finalFile;
        MediaFormat format = MediaFormat.createAudioFormat(MIME, quality.sampleRate, 1);
        format.setInteger(MediaFormat.KEY_AAC_PROFILE, MediaCodecInfo.CodecProfileLevel.AACObjectLC);
        format.setInteger(MediaFormat.KEY_BIT_RATE, quality.bitRate);
        format.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, 16_384);
        codec = MediaCodec.createEncoderByType(MIME);
        try {
            codec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
            codec.start();
            partFile = AudioParts.begin(finalFile);
            try {
                output = new BufferedOutputStream(new FileOutputStream(partFile));
            } catch (IOException | RuntimeException error) {
                AudioParts.release(partFile);
                throw error;
            }
        } catch (IOException | RuntimeException error) {
            codec.release();
            throw error;
        }
    }

    void write(short[] samples, int offset, int count) throws IOException {
        int written = 0;
        while (written < count) {
            int inputIndex = codec.dequeueInputBuffer(TIMEOUT_US);
            if (inputIndex < 0) {
                drain(false);
                continue;
            }
            ByteBuffer input = codec.getInputBuffer(inputIndex);
            input.clear();
            int chunk = Math.min(count - written, input.remaining() / 2);
            if (chunk == 0) throw new IOException("Empty AAC input buffer");
            input.order(ByteOrder.LITTLE_ENDIAN).asShortBuffer().put(samples, offset + written, chunk);
            long presentationUs = samplesQueued * 1_000_000L / quality.sampleRate;
            codec.queueInputBuffer(inputIndex, 0, chunk * 2, presentationUs, 0);
            samplesQueued += chunk;
            written += chunk;
            drain(false);
        }
        // Send each half-second read to the OS before the next blocking microphone read.
        output.flush();
    }

    /** Finishes the file and renames it from .part to .aac. Returns the final file, or null if nothing was encoded. */
    File finish() throws IOException {
        try {
            drain(false);
            int inputIndex = codec.dequeueInputBuffer(TIMEOUT_US * 50);
            if (inputIndex >= 0) {
                long presentationUs = samplesQueued * 1_000_000L / quality.sampleRate;
                codec.queueInputBuffer(inputIndex, 0, 0, presentationUs, MediaCodec.BUFFER_FLAG_END_OF_STREAM);
            }
            drain(true);
        } finally {
            try { output.close(); } finally { releaseCodec(); }
        }
        try {
            if (bytesWritten == 0) {
                Files.delete(partFile.toPath());
                return null;
            }
            Files.move(partFile.toPath(), finalFile.toPath());
            return finalFile;
        } finally {
            AudioParts.release(partFile);
        }
    }

    /** On error the recovery pass validates what made it to disk before publishing it. */
    void abandon() {
        try {
            output.close();
        } catch (IOException ignored) {
        } finally {
            AudioParts.release(partFile);
            releaseCodec();
        }
    }

    long durationMs() {
        return samplesQueued * 1000L / quality.sampleRate;
    }

    private void drain(boolean untilEnd) throws IOException {
        int idleRounds = 0;
        while (true) {
            int outputIndex = codec.dequeueOutputBuffer(info, untilEnd ? TIMEOUT_US : 0);
            if (outputIndex == MediaCodec.INFO_TRY_AGAIN_LATER) {
                if (!untilEnd || ++idleRounds > 100) {
                    return;
                }
                continue;
            }
            if (outputIndex < 0) {
                continue; // format or buffer change; nothing to write
            }
            ByteBuffer encoded = codec.getOutputBuffer(outputIndex);
            boolean config = (info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0;
            if (!config && info.size > 0 && encoded != null) {
                byte[] payload = new byte[info.size];
                encoded.position(info.offset);
                encoded.get(payload);
                output.write(Adts.header(payload.length, quality));
                output.write(payload);
                bytesWritten += payload.length + Adts.HEADER_BYTES;
            }
            codec.releaseOutputBuffer(outputIndex, false);
            if ((info.flags & MediaCodec.BUFFER_FLAG_END_OF_STREAM) != 0) {
                return;
            }
        }
    }

    private void releaseCodec() {
        if (released) return;
        released = true;
        try {
            codec.stop();
        } catch (RuntimeException ignored) {
        }
        codec.release();
    }
}
