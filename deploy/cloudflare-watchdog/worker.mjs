import calendar from "./calendar.generated.json";
import {scheduledMode, tick} from "./core.mjs";

export default {
  async scheduled(controller, env) {
    try {
      scheduledMode(env);
      const result = await tick(calendar, env, {nominal: controller.scheduledTime});
      console.log(JSON.stringify(result));
      if (result.results.some(row => row.error)) throw new Error("recovery_unverified");
    } catch {
      // Provider logs must never contain credentials or request bodies.
      throw new Error("scanner_watchdog_check_failed");
    }
  },
};
