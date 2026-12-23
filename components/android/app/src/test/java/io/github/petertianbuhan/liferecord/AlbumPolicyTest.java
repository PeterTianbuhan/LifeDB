package io.github.petertianbuhan.liferecord;

import org.junit.Test;
import static org.junit.Assert.*;

public class AlbumPolicyTest {
    @Test public void onlyWifiAndOnlyChargingUnlessManual() {
        for (int bits=0; bits<32; bits++) {
            boolean enabled=(bits&1)!=0, manual=(bits&2)!=0, charging=(bits&4)!=0;
            boolean wifi=(bits&8)!=0, cellular=(bits&16)!=0;
            assertEquals(bits==11 || bits==13 || bits==15,
                    AlbumPolicy.canSend(enabled, manual, charging, wifi, cellular));
        }
    }
    @Test public void receiptsNotUploads() {
        assertEquals("等待核对", AlbumPolicy.summary(-1, -1));
        assertEquals("已确认 8,914 / 8,960", AlbumPolicy.summary(8914, 8960));
        assertEquals("已备份 8,960 项", AlbumPolicy.summary(8960, 8960));
        assertTrue(AlbumPolicy.due(300001, 1, true));
        assertFalse(AlbumPolicy.due(300001, 1, false));
        assertTrue(AlbumPolicy.due(1800001, 1, false));
        assertTrue(AlbumPolicy.due(1, 2, false));
    }
}
