// CI runs `npm test` (test/unit/*.test.mjs, from the sealed package.json): this shim registers the W67-max v3 overdrive
// suite that lives beside its modules in mev_bot/v3/test/unit/.
import "../../v3/test/unit/w67max_v3_flashloan_overdrive.test.mjs";
