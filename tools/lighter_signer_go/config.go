package main

import (
	"fmt"
	"strconv"
	"strings"
)

const (
	LockedChainID     uint32 = 300 // testnet (default env)
	DeniedMainnetA    uint32 = 304
	DeniedMainnetB    uint32 = 466324
	MainnetChainID    uint32 = 304    // Sprint 6B: only with LIGHTER_SIGNER_ENV=mainnet
	DeniedRHMainnet   uint32 = 466324 // Lighter on Robinhood Chain mainnet: refused in every env
	DefaultListen            = "127.0.0.1:18080"
	MaxAuthTTLSeconds        = 8 * 60 * 60 // official API-key-signed token max expiry

	EnvTestnet = "testnet"
	EnvMainnet = "mainnet"
)

// mainnetKeyVars are read ONLY when LIGHTER_SIGNER_ENV=mainnet; testnet mode refuses to start if any is set.
var mainnetKeyVars = []string{"LIGHTER_MAINNET_TRADE_SK", "LIGHTER_MAINNET_TRADE_KEY_INDEX",
	"LIGHTER_MAINNET_DMS_SK", "LIGHTER_MAINNET_DMS_KEY_INDEX"}

// testnetKeyVars are refused in mainnet mode (fail closed on a mixed environment).
var testnetKeyVars = []string{"LIGHTER_SIGNER_API_SK", "LIGHTER_TESTNET_API_SK", "LIGHTER_SIGNER_DMS_SK",
	"LIGHTER_TESTNET_DMS_SK", "LIGHTER_SIGNER_API_KEY_INDEX", "LIGHTER_TESTNET_API_KEY_INDEX",
	"LIGHTER_SIGNER_DMS_KEY_INDEX", "LIGHTER_TESTNET_DMS_KEY_INDEX"}

type config struct {
	Listen        string // "127.0.0.1:port" or "unix:///abs/path.sock"
	ChainID       uint32
	AccountIndex  int64
	TradeKeyHex   string
	TradeIndex    uint8
	DMSKeyHex     string
	DMSIndex      uint8
	SingleKeyMode bool
	Env           string // "testnet" (default) | "mainnet"
}

// lockedChainFor returns the only chain id the given env may sign for.
func lockedChainFor(env string) uint32 {
	if env == EnvMainnet {
		return MainnetChainID
	}
	return LockedChainID
}

// envOrDefault maps an empty Env (struct literals in older call sites / tests) to testnet.
func envOrDefault(env string) string {
	if env == "" {
		return EnvTestnet
	}
	return env
}

func parseSignerEnv(env map[string]string) (string, error) {
	raw, present := env["LIGHTER_SIGNER_ENV"]
	if !present || strings.TrimSpace(raw) == "" {
		return EnvTestnet, nil
	}
	if raw != EnvTestnet && raw != EnvMainnet {
		return "", fmt.Errorf("LIGHTER_SIGNER_ENV must be exactly %q or %q", EnvTestnet, EnvMainnet)
	}
	return raw, nil
}

func envMap(pairs []string) map[string]string {
	out := make(map[string]string, len(pairs))
	for _, p := range pairs {
		k, v, ok := strings.Cut(p, "=")
		if ok {
			out[k] = v
		}
	}
	return out
}

func firstEnv(env map[string]string, keys ...string) string {
	for _, k := range keys {
		if v := strings.TrimSpace(env[k]); v != "" {
			return v
		}
	}
	return ""
}

func loadConfig(env map[string]string) (config, error) {
	signerEnv, err := parseSignerEnv(env)
	if err != nil {
		return config{}, err
	}
	if signerEnv == EnvMainnet {
		return loadMainnetConfig(env)
	}
	for _, k := range mainnetKeyVars {
		if strings.TrimSpace(env[k]) != "" {
			return config{}, fmt.Errorf("%s is set but LIGHTER_SIGNER_ENV is testnet; refusing a mixed environment", k)
		}
	}
	cfg := config{Listen: DefaultListen, ChainID: LockedChainID, Env: EnvTestnet}
	if v := firstEnv(env, "LIGHTER_SIGNER_LISTEN"); v != "" {
		cfg.Listen = v
	}
	if v := firstEnv(env, "LIGHTER_SIGNER_CHAIN_ID"); v != "" {
		n, err := strconv.ParseUint(v, 10, 32)
		if err != nil {
			return cfg, fmt.Errorf("LIGHTER_SIGNER_CHAIN_ID must be an integer")
		}
		cfg.ChainID = uint32(n)
	}
	if err := validateChainID(cfg.ChainID); err != nil {
		return cfg, err
	}
	if err := validateListen(cfg.Listen); err != nil {
		return cfg, err
	}
	cfg.TradeKeyHex = firstEnv(env, "LIGHTER_SIGNER_API_SK", "LIGHTER_TESTNET_API_SK")
	if cfg.TradeKeyHex == "" {
		return cfg, fmt.Errorf("missing trade key material in LIGHTER_SIGNER_API_SK (or LIGHTER_TESTNET_API_SK)")
	}
	cfg.DMSKeyHex = firstEnv(env, "LIGHTER_SIGNER_DMS_SK", "LIGHTER_TESTNET_DMS_SK")
	acctRaw := firstEnv(env, "LIGHTER_SIGNER_ACCOUNT_INDEX", "LIGHTER_TESTNET_ACCOUNT_INDEX")
	if acctRaw == "" {
		return cfg, fmt.Errorf("missing LIGHTER_SIGNER_ACCOUNT_INDEX")
	}
	acct, err := strconv.ParseInt(acctRaw, 10, 64)
	if err != nil {
		return cfg, fmt.Errorf("LIGHTER_SIGNER_ACCOUNT_INDEX must be an integer")
	}
	cfg.AccountIndex = acct
	tradeIdx, err := parseAPIKeyIndex(env, "LIGHTER_SIGNER_API_KEY_INDEX", "LIGHTER_TESTNET_API_KEY_INDEX")
	if err != nil {
		return cfg, err
	}
	cfg.TradeIndex = tradeIdx
	dmsIdx, dmsIdxSet, err := parseOptionalAPIKeyIndex(env, "LIGHTER_SIGNER_DMS_KEY_INDEX", "LIGHTER_TESTNET_DMS_KEY_INDEX")
	if err != nil {
		return cfg, err
	}
	if err := applyDMSMode(&cfg, dmsIdx, dmsIdxSet); err != nil {
		return cfg, err
	}
	return cfg, nil
}

// loadMainnetConfig: chain 304 only, dual-key only (separate trade + DMS key material and indexes).
func loadMainnetConfig(env map[string]string) (config, error) {
	cfg := config{Listen: DefaultListen, ChainID: MainnetChainID, Env: EnvMainnet}
	for _, k := range testnetKeyVars {
		if strings.TrimSpace(env[k]) != "" {
			return cfg, fmt.Errorf("%s is set but LIGHTER_SIGNER_ENV is mainnet; mainnet reads only LIGHTER_MAINNET_* key variables", k)
		}
	}
	if v := firstEnv(env, "LIGHTER_SIGNER_LISTEN"); v != "" {
		cfg.Listen = v
	}
	if v := firstEnv(env, "LIGHTER_SIGNER_CHAIN_ID"); v != "" {
		n, err := strconv.ParseUint(v, 10, 32)
		if err != nil {
			return cfg, fmt.Errorf("LIGHTER_SIGNER_CHAIN_ID must be an integer")
		}
		cfg.ChainID = uint32(n)
	}
	if err := validateChainIDForEnv(EnvMainnet, cfg.ChainID); err != nil {
		return cfg, err
	}
	if err := validateListen(cfg.Listen); err != nil {
		return cfg, err
	}
	cfg.TradeKeyHex = firstEnv(env, "LIGHTER_MAINNET_TRADE_SK")
	cfg.DMSKeyHex = firstEnv(env, "LIGHTER_MAINNET_DMS_SK")
	if cfg.TradeKeyHex == "" || cfg.DMSKeyHex == "" {
		return cfg, fmt.Errorf("mainnet refuses single-key mode: both LIGHTER_MAINNET_TRADE_SK and LIGHTER_MAINNET_DMS_SK are required")
	}
	if sameKeyMaterial(cfg.TradeKeyHex, cfg.DMSKeyHex) {
		return cfg, fmt.Errorf("mainnet refuses single-key mode: trade and DMS key material must differ")
	}
	tradeIdx, tset, err := parseOptionalAPIKeyIndex(env, "LIGHTER_MAINNET_TRADE_KEY_INDEX", "LIGHTER_MAINNET_TRADE_KEY_INDEX")
	if err != nil {
		return cfg, err
	}
	dmsIdx, dset, err := parseOptionalAPIKeyIndex(env, "LIGHTER_MAINNET_DMS_KEY_INDEX", "LIGHTER_MAINNET_DMS_KEY_INDEX")
	if err != nil {
		return cfg, err
	}
	if !tset || !dset {
		return cfg, fmt.Errorf("mainnet requires LIGHTER_MAINNET_TRADE_KEY_INDEX and LIGHTER_MAINNET_DMS_KEY_INDEX")
	}
	if tradeIdx == dmsIdx {
		return cfg, fmt.Errorf("mainnet refuses single-key mode: trade and DMS key indexes must differ (both %d)", tradeIdx)
	}
	acctRaw := firstEnv(env, "LIGHTER_SIGNER_ACCOUNT_INDEX", "LIGHTER_MAINNET_ACCOUNT_INDEX")
	if acctRaw == "" {
		return cfg, fmt.Errorf("missing LIGHTER_SIGNER_ACCOUNT_INDEX (or LIGHTER_MAINNET_ACCOUNT_INDEX)")
	}
	acct, err := strconv.ParseInt(acctRaw, 10, 64)
	if err != nil {
		return cfg, fmt.Errorf("LIGHTER_SIGNER_ACCOUNT_INDEX must be an integer")
	}
	cfg.AccountIndex = acct
	cfg.TradeIndex, cfg.DMSIndex, cfg.SingleKeyMode = tradeIdx, dmsIdx, false
	return cfg, nil
}

// validateChainIDForEnv: testnet locks 300 (refuses 304, 466324); mainnet locks 304 (refuses 300, 466324).
func validateChainIDForEnv(env string, id uint32) error {
	switch envOrDefault(env) {
	case EnvTestnet:
		return validateChainID(id)
	case EnvMainnet:
		if id == DeniedRHMainnet {
			return fmt.Errorf("Lighter-on-Robinhood mainnet chain id %d refused in every env", id)
		}
		if id == LockedChainID {
			return fmt.Errorf("testnet chain id %d refused in mainnet env (locked to %d)", id, MainnetChainID)
		}
		if id != MainnetChainID {
			return fmt.Errorf("chain id %d refused (mainnet env is locked to %d)", id, MainnetChainID)
		}
		return nil
	default:
		return fmt.Errorf("unknown signer env %q", env)
	}
}

// applyDMSMode chooses single-key vs dual-slot mode.
//
// Rules:
//   - no DMS SK and no DMS index → single-key (trade slot handles every kind)
//   - no DMS SK, DMS index == trade index → single-key
//   - no DMS SK, DMS index != trade index → refuse (index without material)
//   - DMS SK set, no DMS index → refuse (material without index)
//   - DMS SK set, index == trade, same key material → single-key
//   - DMS SK set, index == trade, different key material → refuse
//   - DMS SK set, distinct allowed index → dual-slot
func applyDMSMode(cfg *config, dmsIdx uint8, dmsIdxSet bool) error {
	dmsKey := cfg.DMSKeyHex
	tradeIdx := cfg.TradeIndex
	switch {
	case dmsKey == "" && !dmsIdxSet:
		return enterSingleKey(cfg)
	case dmsKey == "" && dmsIdxSet:
		if dmsIdx == tradeIdx {
			return enterSingleKey(cfg)
		}
		return fmt.Errorf("LIGHTER_SIGNER_DMS_KEY_INDEX is set to %d without LIGHTER_SIGNER_DMS_SK (or LIGHTER_TESTNET_DMS_SK); omit the index for single-key mode or provide the DMS key for dual-slot mode", dmsIdx)
	case dmsKey != "" && !dmsIdxSet:
		return fmt.Errorf("LIGHTER_SIGNER_DMS_SK is set but LIGHTER_SIGNER_DMS_KEY_INDEX is missing; provide a distinct allowed index for dual-slot mode, or omit the DMS key for single-key mode")
	default:
		if dmsIdx == tradeIdx {
			if sameKeyMaterial(dmsKey, cfg.TradeKeyHex) {
				return enterSingleKey(cfg)
			}
			return fmt.Errorf("LIGHTER_SIGNER_DMS_KEY_INDEX equals the trade index but the key material differs; one API-key index can hold only one key. Use one key (single-key mode) or two distinct indexes (dual-slot mode)")
		}
		cfg.SingleKeyMode = false
		cfg.DMSIndex = dmsIdx
		cfg.DMSKeyHex = dmsKey
		return nil
	}
}

func enterSingleKey(cfg *config) error {
	cfg.SingleKeyMode = true
	cfg.DMSIndex = cfg.TradeIndex
	cfg.DMSKeyHex = cfg.TradeKeyHex
	return nil
}

func sameKeyMaterial(a, b string) bool {
	return normalizeKeyHex(a) == normalizeKeyHex(b)
}

func normalizeKeyHex(s string) string {
	s = strings.ToLower(strings.TrimSpace(s))
	return strings.TrimPrefix(s, "0x")
}

func parseAPIKeyIndex(env map[string]string, key, alt string) (uint8, error) {
	idx, set, err := parseOptionalAPIKeyIndex(env, key, alt)
	if err != nil {
		return 0, err
	}
	if !set {
		return 0, fmt.Errorf("missing %s", key)
	}
	return idx, nil
}

func parseOptionalAPIKeyIndex(env map[string]string, key, alt string) (uint8, bool, error) {
	idxRaw := firstEnv(env, key, alt)
	if idxRaw == "" {
		return 0, false, nil
	}
	idx, err := strconv.ParseUint(idxRaw, 10, 8)
	if err != nil {
		return 0, true, fmt.Errorf("%s must be an integer 0-255", key)
	}
	// Reserved-index policy is also enforced by the Python adapter; refuse the same set here.
	if !allowedAPIKeyIndex(uint8(idx)) {
		return 0, true, fmt.Errorf("%s %d is reserved (allowed 4-156 or 158-254)", key, idx)
	}
	return uint8(idx), true, nil
}

func allowedAPIKeyIndex(idx uint8) bool {
	return (idx >= 4 && idx <= 156) || (idx >= 158 && idx <= 254)
}

func validateChainID(id uint32) error {
	if id == DeniedMainnetA || id == DeniedMainnetB {
		return fmt.Errorf("MAINNET chain id %d refused (locked to testnet %d)", id, LockedChainID)
	}
	if id != LockedChainID {
		return fmt.Errorf("chain id %d refused (this signer is locked to testnet %d)", id, LockedChainID)
	}
	return nil
}

func validateListen(listen string) error {
	if strings.HasPrefix(listen, "unix://") {
		path := strings.TrimPrefix(listen, "unix://")
		if !strings.HasPrefix(path, "/") || strings.Contains(path, "..") {
			return fmt.Errorf("unix listen path must be absolute")
		}
		return nil
	}
	if strings.HasPrefix(listen, "/") {
		// bare absolute socket path
		if strings.Contains(listen, "..") {
			return fmt.Errorf("unix listen path must be absolute")
		}
		return nil
	}
	host, port, ok := strings.Cut(listen, ":")
	if !ok || host != "127.0.0.1" || port == "" {
		return fmt.Errorf("listen address must be 127.0.0.1:port or unix:///abs/path (got a non-loopback or invalid value)")
	}
	n, err := strconv.Atoi(port)
	if err != nil || n <= 0 || n >= 65536 {
		return fmt.Errorf("invalid listen port")
	}
	return nil
}
