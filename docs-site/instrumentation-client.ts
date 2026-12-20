import posthog from "posthog-js";
import { startPostHog } from "../shared/posthog-browser";
import { keepReactWorkingWhenTranslated } from "../shared/translated-dom";

// Before React starts, on every page of this app.
keepReactWorkingWhenTranslated(document);
startPostHog(posthog);
