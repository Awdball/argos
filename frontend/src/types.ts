export interface VariantSpecs {
  gender?: string;
  size?: string;
  colors?: string[];
  must_include?: string[];
  must_exclude?: string[];
}

export interface StructuredSpec {
  brand?: string;
  core_noun?: string;
  model_numbers?: string[];
  must_be_genuine?: boolean;
  kit_geometry?: string;
  platform_fitment?: string;
  condition_floor?: "any" | "new" | "used_good";
  excludes?: string[];
  baseline_source?: string;
}

export interface AiEndpointItem {
  id: string;
  name: string;
  base_url: string;
  model: string;
  api_format: "auto" | "ollama" | "openai";
  has_api_key: boolean;
  authorized_features: Record<string, boolean>;
}

export interface AiEndpointPreset {
  preset_id: string;
  name: string;
  base_url: string;
  model: string;
  api_format: "auto" | "ollama" | "openai";
  requires_api_key: boolean;
}

export interface AiEndpointsState {
  active_endpoint_id: string;
  endpoints: AiEndpointItem[];
  presets: AiEndpointPreset[];
  feature_labels: Record<string, string>;
}

export interface UserProfile {
  id: number;
  username: string;
  email?: string | null;
  display_name: string;
  is_admin: boolean;
  home_postal: string;
  home_city: string;
  home_lat?: number | null;
  home_lon?: number | null;
  craigslist_site: string;
  facebook_city_slug: string;
  locale_configured: boolean;
  telegram_chat_id?: number | null;
  pushover_user_key?: string;
  pushover_device?: string;
  has_pushover_api_token?: boolean;
  default_wishlist_visibility: WishlistVisibility;
  created_at?: string | null;
}

export type WishlistVisibility = "private" | "circle" | "selected_users" | "all_users";

export interface AuthState {
  authenticated: boolean;
  require_auth: boolean;
  auth_method: string;
  user: UserProfile | null;
  remaining_recovery_codes: number;
  notifications?: {
    pushover_enabled: boolean;
    pushover_server_app_configured: boolean;
    telegram_bot_configured: boolean;
    telegram_bot_handle: string;
  };
}

export interface DealListing {
  id: number;
  watch_item_id: number;
  watch_name?: string;
  provider: string;
  provider_display?: string;
  url: string;
  title: string;
  price_usd: number;
  shipping_usd: number;
  landed_cost_usd: number;
  condition: string;
  location_text: string;
  distance_miles?: number | null;
  deal_score: number;
  deal_reason: string;
  state: string;
  verification_status?: "verified_live" | "unverified" | "dead" | "stale";
  last_verified_at?: string | null;
  score_breakdown?: {
    reasons?: string[];
    spec_note?: string;
    spec_delta?: number;
    effective_target_usd?: number | null;
    landed_cost_usd?: number;
  };
  meets_target?: boolean;
  pct_vs_baseline?: number | null;
  last_seen_at?: string | null;
}

export interface RetailerMatrixRow {
  domain: string;
  name: string;
  uncommon?: boolean;
  notes?: string;
  price_usd?: number | null;
  display_price_usd?: number | null;
  pct_vs_baseline?: number | null;
  meets_target?: boolean;
  url?: string | null;
  title?: string;
  status?: string;
  status_label?: string;
  listing_id?: number | null;
  is_live?: boolean;
  source_detail?: string;
  observed_at?: string | null;
}

export interface GiftListSummary {
  id: number;
  name: string;
  recipient_name: string;
  public_token: string;
  allow_claim: boolean;
  is_unified?: boolean;
  is_owner?: boolean;
  collaborator_user_ids?: number[];
  share_url: string;
  item_count?: number;
  items?: WatchItemView[];
}

export interface WatchItemView {
  id: number;
  user_id?: number | null;
  owner?: {
    id: number;
    username: string;
    display_name: string;
    home_postal: string;
    craigslist_site: string;
  } | null;
  name: string;
  raw_request: string;
  category: string;
  search_queries: string[];
  required_tokens: unknown[];
  negative_keywords: string[];
  retail_baseline_usd?: number | null;
  retail_baseline_provenance?: string[];
  new_deal_target_usd?: number | null;
  used_deal_target_usd?: number | null;
  deal_likelihood: string;
  active_providers: string[];
  radius_miles: number;
  is_hot: boolean;
  watch_mode: "deal" | "in_stock" | "wishlist_only";
  watch_url: string;
  last_stock_state: string;
  status: string;
  research_status: "queued" | "researching" | "ready" | "failed";
  research_error: string;
  is_wishlisted: boolean;
  wishlist_visibility: WishlistVisibility;
  wishlist_notes: string;
  gift_list_id?: number | null;
  gift_list_ids?: number[];
  gift_list_name?: string;
  gift_recipient_name?: string;
  gift_recipient_names?: string[];
  pinned_url?: string;
  variant_specs?: VariantSpecs;
  structured_spec?: StructuredSpec;
  north_america_only?: boolean;
  max_active_deals?: number;
  shared_viewer_ids: number[];
  induction_summary: string;
  image_url: string;
  has_image: boolean;
  image_endpoint: string;
  best_retail?: {
    domain: string;
    name: string;
    price_usd: number;
    url: string;
    meets_target?: boolean;
    pct_vs_baseline?: number | null;
    is_live?: boolean;
    status_label?: string;
    source_detail?: string;
    observed_at?: string | null;
  } | null;
  best_secondhand?: DealListing | null;
  viable_secondhand_deals: DealListing[];
  retailer_matrix: RetailerMatrixRow[];
  target_gap?: {
    new_delta_usd?: number | null;
    used_delta_usd?: number | null;
    new_meets_target?: boolean;
    used_meets_target?: boolean;
  };
  claim?: {
    is_claimed: boolean;
    claim_status: string;
    claimed_by_me: boolean;
    claimed_at?: string | null;
  } | null;
  last_checked_at?: string | null;
}

export interface DashboardPayload {
  home_postal: string;
  users: UserProfile[];
  gift_lists?: GiftListSummary[];
  summary: {
    watches_total: number;
    watches_active: number;
    watches_hot: number;
    viable_secondhand_count: number;
    below_target_retail_count: number;
    best_discount_pct?: number | null;
    open_gaps_count: number;
    providers_configured: number;
    providers_total: number;
  };
  items: WatchItemView[];
  all_secondhand_deals: (DealListing & { used_deal_target_usd?: number | null; retail_baseline_usd?: number | null; image_endpoint?: string })[];
  providers: Array<{
    name: string;
    display_name: string;
    market_type: string;
    configured: boolean;
    calls_this_month: number;
    spent_this_month_usd: number;
  }>;
  provider_gaps: Array<{
    id: number;
    domain: string;
    retailer_name: string;
    recommended_by: string;
    reason: string;
    sample_item: string;
    status: string;
    occurrences: number;
    last_seen_at?: string | null;
  }>;
  hermes: {
    active: { operation: string; detail: string; target_domain: string } | null;
    recent: Array<{ id: number; operation: string; status: string; detail: string; started_at: string; duration_seconds?: number | null }>;
  };
}

export interface WishlistPayload {
  mine: WatchItemView[];
  shared: Array<{
    owner: { id: number; username: string; display_name: string };
    items: WatchItemView[];
  }>;
  gift_lists?: GiftListSummary[];
  circle_viewer_ids: number[];
  default_wishlist_visibility: WishlistVisibility;
  shareable_users: Array<{ id: number; username: string; display_name: string }>;
  public_share?: {
    enabled: boolean;
    share_token: string;
    share_url: string;
    allow_claim: boolean;
    worker_configured: boolean;
  };
}

export interface InviteRecord {
  id: number;
  label: string;
  invited_email?: string | null;
  role_is_admin: boolean;
  max_uses: number;
  uses_count: number;
  expires_at?: string | null;
  revoked_at?: string | null;
  created_at?: string | null;
  status?: string;
  is_active: boolean;
}
