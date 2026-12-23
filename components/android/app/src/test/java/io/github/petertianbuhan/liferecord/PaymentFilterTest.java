package io.github.petertianbuhan.liferecord;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNull;

import org.junit.Test;

public class PaymentFilterTest {
    @Test
    public void keepsWeChatPayButNeverChats() {
        assertEquals("微信支付", PaymentFilter.label("com.tencent.mm", "微信支付", "微信支付凭证 已支付¥32.00"));
        assertNull("a chat that mentions paying is still a chat",
                PaymentFilter.label("com.tencent.mm", "小林", "这次出游可以用支付宝付款吗？"));
        assertNull(PaymentFilter.label("com.tencent.mm", "周末出游群", "小林: 微信支付一下吧 ¥20.00"));
    }

    @Test
    public void weChatTransferKeepsOnlyTheMarker() {
        String label = PaymentFilter.label("com.tencent.mm", "小林", "小林: 晚饭钱 [转账]请收款");
        assertEquals("微信转账", label);
        assertEquals("[转账]请收款", PaymentFilter.textToStore(label, "小林: 晚饭钱 [转账]请收款"));
    }

    @Test
    public void bankSmsButNotVerificationCodes() {
        assertEquals("短信", PaymentFilter.label("com.hihonor.mms", "95555",
                "【招商银行】您账户1234于11月02日12:30在美团消费人民币32.00元"));
        assertNull(PaymentFilter.label("com.hihonor.mms", "95555",
                "【招商银行】验证码 123456，您正在支付 32.00 元，请勿泄露"));
        assertNull("ordinary texts are dropped", PaymentFilter.label("com.hihonor.mms", "妈妈", "晚上回来吃饭吗"));
    }

    @Test
    public void ordersAndPaymentsNeedTheirWords() {
        assertEquals("美团外卖", PaymentFilter.label("com.sankuai.meituan.takeoutnew", "订单已送达", "您的外卖已送达，祝您用餐愉快"));
        assertNull("marketing is dropped", PaymentFilter.label("com.taobao.taobao", "双十一", "限时狂欢 爆款直降"));
        assertEquals("支付宝", PaymentFilter.label("com.eg.android.AlipayGphone", "支付宝", "你有一笔 18.50 元的付款"));
        assertNull("other apps are never kept", PaymentFilter.label("com.tencent.mobileqq", "群", "付款 18.50"));
    }

    @Test
    public void cleanFoldsAndTrims() {
        assertEquals("a b", PaymentFilter.clean("  a\n\n b "));
        assertEquals(PaymentFilter.MAX_TEXT, PaymentFilter.clean("x".repeat(1000)).length());
    }
}
