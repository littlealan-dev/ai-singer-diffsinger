export type BillingInterval = "annual" | "monthly";

export type BillingPlanKey =
  | "free"
  | "solo_monthly"
  | "solo_annual"
  | "choir_early_monthly"
  | "choir_early_annual"
  | "choir_monthly"
  | "choir_annual"
  | "max_early_monthly"
  | "max_early_annual";

export type PlanFamily = "free" | "solo" | "choir" | "max";

export type PlanCardKey = "free" | "solo" | "choir" | "max";

type PaidPrice = {
  monthlyCents: number;
  annualCents: number;
  monthlyPlanKey: BillingPlanKey;
  annualPlanKey: BillingPlanKey;
  originalMonthlyCents?: number;
  originalAnnualCents?: number;
};

type PlanBase = {
  cardKey: PlanCardKey;
  family: PlanFamily;
  name: string;
  subtitle: string;
  monthlyCredits: number;
  audioMinutes: number;
  features: string[];
  badge?: string;
  price?: PaidPrice;
};

export type DisplayPlan = PlanBase & {
  planKey: BillingPlanKey;
  priceLabel: string;
  priceSuffix: string;
  originalPriceLabel?: string;
  secondaryPrice?: string;
  originalSecondaryPrice?: string;
  savingsLabel?: string;
  creditsAmountLabel: string;
  creditsLabel: string;
  audioLabel: string;
};

type DisplayPlanOptions = {
  choirEarlySupporterEnabled?: boolean;
  /** Max is sold only at its founding price: with the offer off, its card is not shown. */
  maxEarlySupporterEnabled?: boolean;
  /** A sale on the Pro and Max annual plans (the server applies the matching Stripe coupon). */
  annualPromo?: AnnualPromo;
  activePlanKey?: BillingPlanKey;
  now?: Date;
};

export type AnnualPromo = { percentOff: number; endsAt: Date; label: string };

/** The sale from build settings: a percentage off and an end time; anything missing is no sale. */
export function annualPromoFromEnv(
  percentOff: string | undefined,
  endsAt: string | undefined,
  label: string | undefined
): AnnualPromo | undefined {
  const percent = Number(percentOff);
  const end = endsAt ? new Date(endsAt) : null;
  if (!Number.isFinite(percent) || percent <= 0 || percent >= 100 || !end || Number.isNaN(end.getTime())) {
    return undefined;
  }
  return { percentOff: percent, endsAt: end, label: label?.trim() || "Sale" };
}

export const INCLUDED_IN_EVERY_PLAN_FEATURES = [
  "MusicXML upload",
  "Live score preview",
  "Intelligent SATB splitting",
  "Verse and part selection",
  "AI voice and style controls",
];

const BASE_PLANS: PlanBase[] = [
  {
    cardKey: "free",
    family: "free",
    name: "Free",
    subtitle: "Try it out",
    monthlyCredits: 8,
    audioMinutes: 4,
    features: ["About 1 full song per month", "Access to limited AI voices"],
  },
  {
    cardKey: "solo",
    family: "solo",
    name: "Solo",
    subtitle: "For independent singers and creators",
    monthlyCredits: 30,
    audioMinutes: 15,
    features: [
      "Roughly 3-4 full songs per month",
      "Full commercial rights",
      "Access to all AI voices",
      "Sing All: every vocal part sung in one go",
      "Sing All renders on a powerful GPU: about 2x-3x faster",
    ],
    badge: "Most Popular",
    price: {
      monthlyCents: 699,
      annualCents: 6900,
      monthlyPlanKey: "solo_monthly",
      annualPlanKey: "solo_annual",
    },
  },
  {
    cardKey: "choir",
    family: "choir",
    name: "Pro",
    subtitle: "For choirs and studios",
    monthlyCredits: 120,
    audioMinutes: 60,
    features: [
      "All features in Solo",
      "Enough for 3-4 full choir songs with all 4 SATB parts",
      "Or 1 demo pack: a 4-part song in lyrics and solfège, with full and part-dominant mixes",
    ],
    badge: "Founding Offer",
  },
  {
    cardKey: "max",
    family: "max",
    name: "Max",
    subtitle: "For busy choirs, teachers and studios",
    monthlyCredits: 400,
    audioMinutes: 200,
    features: [
      "All features in Solo",
      "Enough for 10+ full choir songs with all 4 SATB parts",
      "Or 5-6 demo packs: a 4-part song in lyrics and solfège, with full and part-dominant mixes",
    ],
    badge: "Founding Offer",
    price: {
      monthlyCents: 3999,
      annualCents: 39900,
      monthlyPlanKey: "max_early_monthly",
      annualPlanKey: "max_early_annual",
      originalMonthlyCents: 4999,
      originalAnnualCents: 49900,
    },
  },
];

const paidPlanKeys = new Set<BillingPlanKey>([
  "solo_monthly",
  "solo_annual",
  "choir_early_monthly",
  "choir_early_annual",
  "choir_monthly",
  "choir_annual",
  "max_early_monthly",
  "max_early_annual",
]);

export function getDisplayPlans(
  interval: BillingInterval = "annual",
  options: DisplayPlanOptions = {}
): DisplayPlan[] {
  const choirEarlySupporterEnabled = options.choirEarlySupporterEnabled ?? true;
  const maxEarlySupporterEnabled = options.maxEarlySupporterEnabled ?? false;
  const plans = BASE_PLANS.filter((plan) => plan.cardKey !== "max" || maxEarlySupporterEnabled);
  return plans.map((plan) => {
    const price = plan.cardKey === "choir" ? getChoirPrice(choirEarlySupporterEnabled) : plan.price;
    if (!price) {
      return {
        ...plan,
        planKey: "free",
        priceLabel: "$0",
        priceSuffix: "/mo",
        creditsAmountLabel: `${plan.monthlyCredits} credits`,
        creditsLabel: `${plan.monthlyCredits} credits reset every month`,
        audioLabel: `About ${plan.audioMinutes} minutes of vocal audio monthly`,
      };
    }

    const isAnnual = interval === "annual";
    const monthlyEquivalentCents = isAnnual ? Math.round(price.annualCents / 12) : price.monthlyCents;
    const originalMonthlyEquivalentCents =
      price.originalMonthlyCents && price.originalAnnualCents
        ? isAnnual
          ? Math.round(price.originalAnnualCents / 12)
          : price.originalMonthlyCents
        : undefined;
    const discountPercent = calculateDiscountPercent(
      isAnnual ? price.originalAnnualCents : price.originalMonthlyCents,
      isAnnual ? price.annualCents : price.monthlyCents
    );
    const annualSavings = Math.round(
      ((price.monthlyCents * 12 - price.annualCents) / (price.monthlyCents * 12)) * 100
    );

    const display: DisplayPlan = {
      ...plan,
      price,
      planKey: isAnnual ? price.annualPlanKey : price.monthlyPlanKey,
      priceLabel: formatPrice(monthlyEquivalentCents, { wholeDollars: isAnnual }),
      priceSuffix: "/mo",
      originalPriceLabel: originalMonthlyEquivalentCents
        ? formatPrice(originalMonthlyEquivalentCents, { wholeDollars: isAnnual })
        : undefined,
      originalSecondaryPrice:
        isAnnual && price.originalAnnualCents ? formatPrice(price.originalAnnualCents) : undefined,
      secondaryPrice: isAnnual ? `${formatPrice(price.annualCents)} billed yearly` : undefined,
      savingsLabel: discountPercent
        ? `${discountPercent}% off`
        : isAnnual
          ? `Save ${annualSavings}%`
          : undefined,
      creditsAmountLabel: `${plan.monthlyCredits} credits`,
      creditsLabel: `${plan.monthlyCredits} credits reset every month`,
      audioLabel: `About ${plan.audioMinutes} minutes of vocal audio monthly`,
    };
    return withAnnualPromo(display, plan, price, isAnnual, options);
  });
}

export function isPaidPlanKey(planKey: string | null | undefined): planKey is BillingPlanKey {
  return Boolean(planKey && paidPlanKeys.has(planKey as BillingPlanKey));
}

export function isBillingPlanKey(planKey: string | null | undefined): planKey is BillingPlanKey {
  return planKey === "free" || isPaidPlanKey(planKey);
}

export function isCurrentPlanCard(activePlanKey: BillingPlanKey | null | undefined, plan: DisplayPlan): boolean {
  if (!activePlanKey) return false;
  if (plan.cardKey === "free") return activePlanKey === "free";
  if (plan.cardKey === "solo") return activePlanKey === "solo_monthly" || activePlanKey === "solo_annual";
  if (plan.cardKey === "max") return activePlanKey === "max_early_monthly" || activePlanKey === "max_early_annual";
  return (
    activePlanKey === "choir_early_monthly" ||
    activePlanKey === "choir_early_annual" ||
    activePlanKey === "choir_monthly" ||
    activePlanKey === "choir_annual"
  );
}

/**
 * What switching from the active plan to a card's plan does, as Stripe's portal applies it
 * (checked in test mode): a dearer plan per month, or the same plan moving to annual, applies
 * now with the difference paid today; a cheaper plan, or the same plan moving to monthly, waits
 * for the renewal date.
 */
export type PlanChangeKind = "current" | "upgrade" | "downgrade" | "switch_to_annual" | "switch_to_monthly";

export function getPlanChangeKind(
  activePlanKey: BillingPlanKey | null | undefined,
  targetPlanKey: BillingPlanKey
): PlanChangeKind | null {
  const active = paidPlanPrice(activePlanKey);
  const target = paidPlanPrice(targetPlanKey);
  if (!active || !target) return null;
  if (active.family === target.family) {
    if (active.interval === target.interval) return "current";
    return target.interval === "annual" ? "switch_to_annual" : "switch_to_monthly";
  }
  return target.monthlyEquivalentCents > active.monthlyEquivalentCents ? "upgrade" : "downgrade";
}

/** Whether Stripe applies this change straight away (and charges today), not at renewal. */
export function planChangeAppliesNow(kind: PlanChangeKind): boolean {
  return kind === "upgrade" || kind === "switch_to_annual";
}

function paidPlanPrice(
  planKey: BillingPlanKey | null | undefined
): { family: PlanFamily; interval: BillingInterval; monthlyEquivalentCents: number } | null {
  for (const choirEarlySupporterEnabled of [true, false]) {
    for (const plan of BASE_PLANS) {
      const price = plan.cardKey === "choir" ? getChoirPrice(choirEarlySupporterEnabled) : plan.price;
      if (!price) continue;
      if (price.monthlyPlanKey === planKey) {
        return { family: plan.family, interval: "monthly", monthlyEquivalentCents: price.monthlyCents };
      }
      if (price.annualPlanKey === planKey) {
        return { family: plan.family, interval: "annual", monthlyEquivalentCents: price.annualCents / 12 };
      }
    }
  }
  return null;
}

export function formatPlanName(planKey: BillingPlanKey | null | undefined): string {
  switch (planKey) {
    case "solo_monthly":
      return "Solo monthly";
    case "solo_annual":
      return "Solo annual";
    case "choir_early_monthly":
    case "choir_monthly":
      return "Choir monthly";
    case "choir_early_annual":
    case "choir_annual":
      return "Choir annual";
    case "max_early_monthly":
      return "Max monthly";
    case "max_early_annual":
      return "Max annual";
    default:
      return "Free";
  }
}

export function formatPlanBadge(planKey: BillingPlanKey | null | undefined): "Free" | "Solo" | "Pro" | "Max" {
  if (planKey === "solo_monthly" || planKey === "solo_annual") {
    return "Solo";
  }
  if (
    planKey === "choir_early_monthly" ||
    planKey === "choir_early_annual" ||
    planKey === "choir_monthly" ||
    planKey === "choir_annual"
  ) {
    return "Pro";
  }
  if (planKey === "max_early_monthly" || planKey === "max_early_annual") {
    return "Max";
  }
  return "Free";
}

function getChoirPrice(earlySupporterEnabled: boolean): PaidPrice {
  if (earlySupporterEnabled) {
    return {
      monthlyCents: 1999,
      annualCents: 19900,
      monthlyPlanKey: "choir_early_monthly",
      annualPlanKey: "choir_early_annual",
      originalMonthlyCents: 2499,
      originalAnnualCents: 24900,
    };
  }
  return {
    monthlyCents: 2499,
    annualCents: 24900,
    monthlyPlanKey: "choir_monthly",
    annualPlanKey: "choir_annual",
  };
}

function calculateDiscountPercent(originalCents: number | undefined, currentCents: number): number | undefined {
  if (!originalCents || originalCents <= currentCents) {
    return undefined;
  }
  return Math.round(((originalCents - currentCents) / originalCents) * 100);
}

/** On sale: a Pro or Max annual card shows the first year's price, then the price it renews at. */
function withAnnualPromo(
  display: DisplayPlan,
  plan: PlanBase,
  price: PaidPrice,
  isAnnual: boolean,
  { annualPromo: promo, activePlanKey, now = new Date() }: DisplayPlanOptions
): DisplayPlan {
  if (!promo || !isAnnual || (plan.cardKey !== "choir" && plan.cardKey !== "max") || now >= promo.endsAt) {
    return display;
  }
  const changeKind = getPlanChangeKind(activePlanKey, display.planKey);
  if (changeKind && !planChangeAppliesNow(changeKind)) {
    return display;
  }
  const firstYearCents = Math.round((price.annualCents * (100 - promo.percentOff)) / 100);
  return {
    ...display,
    badge: promo.label,
    priceLabel: formatPrice(Math.round(firstYearCents / 12), { wholeDollars: true }),
    originalPriceLabel: formatPrice(Math.round(price.annualCents / 12), { wholeDollars: true }),
    secondaryPrice: `${formatPrice(firstYearCents)} for the first year, then ${formatPrice(price.annualCents)}/yr`,
    originalSecondaryPrice: undefined,
    savingsLabel: `${promo.percentOff}% off`,
  };
}

function formatPrice(cents: number, options: { wholeDollars?: boolean } = {}): string {
  const amount = cents / 100;
  if (options.wholeDollars) {
    return `$${Math.round(amount)}`;
  }
  return `$${amount.toFixed(Number.isInteger(amount) ? 0 : 2)}`;
}
