import { useEffect } from "react";
import { marketingUrl } from "./constants";

/** Sends an old app address to its page on the marketing site. */
export default function MarketingRedirect({ path }: { path: string }) {
  useEffect(() => {
    window.location.replace(marketingUrl(path));
  }, [path]);

  return null;
}
