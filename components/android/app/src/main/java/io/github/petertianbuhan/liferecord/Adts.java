package io.github.petertianbuhan.liferecord;

/** ADTS headers for AAC-LC, mono. Each AAC frame carries its own header, so a cut-off file stays readable. */
final class Adts {
    static final int HEADER_BYTES = 7;
    static final int SAMPLES_PER_FRAME = 1024;

    private static final int PROFILE_LC = 1; // ADTS profile = audio object type (2) - 1
    private static final int CHANNELS_MONO = 1;

    private Adts() {
    }

    static byte[] header(int payloadBytes, AudioQuality quality) {
        if (quality == AudioQuality.OFF || payloadBytes < 0) throw new IllegalArgumentException();
        int frameLength = payloadBytes + HEADER_BYTES;
        if (frameLength > 0x1FFF) {
            throw new IllegalArgumentException("AAC frame too large: " + payloadBytes);
        }
        byte[] header = new byte[HEADER_BYTES];
        header[0] = (byte) 0xFF;
        header[1] = (byte) 0xF1; // MPEG-4, no CRC
        header[2] = (byte) ((PROFILE_LC << 6) | (quality.frequencyIndex << 2) | (CHANNELS_MONO >> 2));
        header[3] = (byte) (((CHANNELS_MONO & 3) << 6) | (frameLength >> 11));
        header[4] = (byte) ((frameLength >> 3) & 0xFF);
        header[5] = (byte) (((frameLength & 7) << 5) | 0x1F);
        header[6] = (byte) 0xFC;
        return header;
    }

    /** Frame length (header included) read back from a header, or -1 if the bytes are not an ADTS header. */
    static int frameLength(byte[] data, int offset) {
        if (data.length - offset < HEADER_BYTES || (data[offset] & 0xFF) != 0xFF || (data[offset + 1] & 0xF0) != 0xF0) {
            return -1;
        }
        return ((data[offset + 3] & 0x03) << 11) | ((data[offset + 4] & 0xFF) << 3) | ((data[offset + 5] & 0xE0) >> 5);
    }
}
