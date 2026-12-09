"""Unit tests for the optional dynamic Sub2API frontend fixed-tier patcher."""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.patch_sub2_frontend import patch_payment_view, patch_zh_locale, run  # noqa: E402

SAMPLE_PAYMENT_VIEW = (
    'const presets=[10,20,50,100,200,500,1e3,2e3,5e3];'
    'const grid={class:"grid grid-cols-3 gap-x-4 gap-y-4 pt-2"};'
    'const btn=e("span",Va,a(h),1),x.value?(s(),l("span",{key:1})):v("",!0)],10,'
    'const custom=e("div",null,[e("label",La,a(o(t)("payment.customAmount")),1),'
    'e("div",Da,[e("span",null,"¥"),e("input",{type:"text",inputmode:"decimal",value:foo},null,40,Ia)])]);'
    'sub.value&&tabs.push({key:"subscription",label:t("payment.tabSubscribe")}),'
    'route.query.tab==="subscription"&&sub.value&&setTab("subscription");'
)

SAMPLE_ZH_LOCALE = (
    '{buySubscription:"充值/订阅",'
    'purchase:{title:"充值/订阅",description:"通过内嵌页面完成充值/订阅"},'
    'payment:{title:"充值/订阅"},'
    'quickAmounts:"快捷金额"}'
)


class FrontendPatchTests(unittest.TestCase):
    def test_patch_and_repatch_with_dynamic_tiers(self):
        patched, notes = patch_payment_view(SAMPLE_PAYMENT_VIEW, tiers=[1, 5, 10, 50, 100])
        self.assertIn("/*wp-tiers*/[1,5,10,50,100]", patched)
        self.assertIn('"¥"+a(h)', patched)
        self.assertNotIn("payment.customAmount", patched)
        self.assertNotIn("payment.tabSubscribe", patched)
        self.assertIn('!1&&route.query.tab==="subscription"&&sub.value', patched)
        self.assertIn("tiers_array=1", notes)

        # Re-patch to a completely new set of tiers idempotently!
        repatched, notes2 = patch_payment_view(patched, tiers=[10, 20, 50, 200])
        self.assertIn("/*wp-tiers*/[10,20,50,200]", repatched)
        self.assertNotIn("[1,5,10,50,100]", repatched)
        self.assertIn("tiers_array=updated(1)", notes2)

    def test_keep_subscription_and_custom_amount_options(self):
        patched, _ = patch_payment_view(
            SAMPLE_PAYMENT_VIEW,
            tiers=[5, 25, 100],
            hide_custom_amount=False,
            hide_subscription_tab=False,
        )
        self.assertIn("/*wp-tiers*/[5,25,100]", patched)
        self.assertIn("payment.customAmount", patched)
        self.assertIn("payment.tabSubscribe", patched)
        self.assertNotIn("!1&&route.query.tab", patched)

    def test_zh_locale_patch(self):
        patched, _ = patch_zh_locale(SAMPLE_ZH_LOCALE, hide_subscription_tab=True)
        self.assertIn('buySubscription:"余额充值"', patched)
        self.assertIn('quickAmounts:"选择充值档位"', patched)

        patched_keep, _ = patch_zh_locale(SAMPLE_ZH_LOCALE, hide_subscription_tab=False)
        self.assertIn('buySubscription:"充值/订阅"', patched_keep)
        self.assertIn('quickAmounts:"选择充值档位"', patched_keep)

    def test_run_backup_and_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = pathlib.Path(tmp)
            pv = assets / "PaymentView-Abc123.js"
            zh = assets / "zh-Def456.js"
            pv.write_text(SAMPLE_PAYMENT_VIEW, encoding="utf-8")
            zh.write_text(SAMPLE_ZH_LOCALE, encoding="utf-8")

            run(assets, tiers=[10, 50], backup=True, dry_run=True)
            self.assertEqual(pv.read_text(encoding="utf-8"), SAMPLE_PAYMENT_VIEW)
            self.assertFalse((assets / "PaymentView-Abc123.js.orig.bak").exists())

            run(assets, tiers=[10, 50], backup=True, dry_run=False)
            self.assertTrue((assets / "PaymentView-Abc123.js.orig.bak").exists())
            self.assertIn("/*wp-tiers*/[10,50]", pv.read_text(encoding="utf-8"))
            self.assertIn('quickAmounts:"选择充值档位"', zh.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
