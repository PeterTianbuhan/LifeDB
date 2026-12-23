package io.github.petertianbuhan.liferecord;

import java.util.HashMap;
import java.util.Map;
import java.util.Set;
import java.util.regex.Pattern;

/**
 * Decides which notifications are about money or orders. Everything else is dropped on the phone
 * and never written or uploaded, so the rules lean towards keeping too little rather than too much:
 * WeChat chats and SMS verification codes must never pass.
 */
final class PaymentFilter {
    static final int MAX_TEXT = 300;

    private enum Rule { PAYMENT, WECHAT, ORDER, SMS }

    private static final class App {
        final String label;
        final Rule rule;

        App(String label, Rule rule) {
            this.label = label;
            this.rule = rule;
        }
    }

    private static final Map<String, App> APPS = new HashMap<>();

    static {
        APPS.put("com.eg.android.AlipayGphone", new App("支付宝", Rule.PAYMENT));
        APPS.put("com.unionpay", new App("云闪付", Rule.PAYMENT));
        APPS.put("com.tencent.mm", new App("微信支付", Rule.WECHAT));
        APPS.put("com.taobao.taobao", new App("淘宝", Rule.ORDER));
        APPS.put("com.tmall.wireless", new App("天猫", Rule.ORDER));
        APPS.put("com.taobao.idlefish", new App("闲鱼", Rule.ORDER));
        APPS.put("com.jingdong.app.mall", new App("京东", Rule.ORDER));
        APPS.put("com.xunmeng.pinduoduo", new App("拼多多", Rule.ORDER));
        APPS.put("com.sankuai.meituan", new App("美团", Rule.ORDER));
        APPS.put("com.sankuai.meituan.takeoutnew", new App("美团外卖", Rule.ORDER));
        APPS.put("me.ele", new App("饿了么", Rule.ORDER));
        APPS.put("com.sdu.didi.psnger", new App("滴滴", Rule.ORDER));
        APPS.put("com.MobileTicket", new App("12306", Rule.ORDER));
        APPS.put("com.hihonor.mms", new App("短信", Rule.SMS));
        APPS.put("com.android.mms", new App("短信", Rule.SMS));
        APPS.put("com.huawei.message", new App("短信", Rule.SMS));
        APPS.put("com.google.android.apps.messaging", new App("短信", Rule.SMS));
    }

    /** Titles WeChat uses for its payment service accounts. Chat notifications carry the sender's name. */
    private static final Set<String> WECHAT_PAY_TITLES = Set.of("微信支付", "微信收款助手", "微信支付商家助手");

    private static final Pattern MONEY_WORDS = Pattern.compile("支付|付款|消费|扣款|收款|到账|退款|转账|还款|交易|支出|收入");
    private static final Pattern ORDER_WORDS = Pattern.compile(
            "订单|下单|支付|付款|接单|出餐|配送|骑手|送达|发货|揽收|派送|签收|取件|退款|行程|车费|出票|已完成");
    private static final Pattern BANK_WORDS = Pattern.compile("消费|支出|支付|扣款|转出|入账|存入|收入|退款|还款|转账");
    private static final Pattern AMOUNT = Pattern.compile("\\d+\\.\\d{2}");
    private static final Pattern SECRET = Pattern.compile("验证码|校验码|动态码|动态密码|确认码|激活码");

    private PaymentFilter() {
    }

    /** Returns a short name for the source ("支付宝", "美团外卖"...) if the notification is kept, else null. */
    static String label(String packageName, String title, String text) {
        App app = APPS.get(packageName);
        if (app == null) {
            return null;
        }
        String t = title == null ? "" : title.trim();
        String body = text == null ? "" : text;
        String all = t + " " + body;
        switch (app.rule) {
            case PAYMENT:
                return MONEY_WORDS.matcher(all).find() ? app.label : null;
            case WECHAT:
                if (WECHAT_PAY_TITLES.contains(t)) {
                    return app.label;
                }
                // A transfer inside a chat shows as "[转账]" in the preview; keep only that, not the chat.
                return body.contains("[转账]") ? "微信转账" : null;
            case ORDER:
                return ORDER_WORDS.matcher(all).find() ? app.label : null;
            case SMS:
                if (SECRET.matcher(all).find()) {
                    return null;
                }
                return BANK_WORDS.matcher(body).find() && AMOUNT.matcher(body).find() ? app.label : null;
            default:
                return null;
        }
    }

    /** What is stored: one line, at most {@link #MAX_TEXT} characters. */
    static String clean(String text) {
        if (text == null) {
            return "";
        }
        String line = text.replaceAll("\\s+", " ").trim();
        return line.length() > MAX_TEXT ? line.substring(0, MAX_TEXT) : line;
    }

    /**
     * For a WeChat transfer keep the marker but not the chat around it: the sender name stays in the
     * title, the preview becomes just "[转账]..." from the marker on.
     */
    static String textToStore(String label, String text) {
        String line = clean(text);
        if ("微信转账".equals(label)) {
            int at = line.indexOf("[转账]");
            return at >= 0 ? line.substring(at) : line;
        }
        return line;
    }
}
