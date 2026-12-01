package main

import (
	"fmt"
	"strconv"
	"strings"
)

const (
	LockedChainID     uint32 = 300
	DeniedMainnetA    uint32 = 304
	DeniedMainnetB    uint32 = 466324
	DefaultListen            = "127.0.0.1:18080"
	MaxAuthTTLSeconds        = 8 * 60 * 60 // official API-key-signed token max expiry
)

type config struct {
	Listen       string // "127.0.0.1:port" or "unix:///abs/path.sock"
	ChainID      uint32
	AccountIndex int64
	TradeKeyHex  string
	TradeIndex   uint8
	DMSKeyHex    string
	DMSIndex     uint8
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
	cfg := config{Listen: DefaultListen, ChainID: LockedChainID}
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
	if cfg.DMSKeyHex == "" {
		return cfg, fmt.Errorf("missing DMS key material in LIGHTER_SIGNER_DMS_SK (or LIGHTER_TESTNET_DMS_SK)")
	}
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
	dmsIdx, err := parseAPIKeyIndex(env, "LIGHTER_SIGNER_DMS_KEY_INDEX", "LIGHTER_TESTNET_DMS_KEY_INDEX")
	if err != nil {
		return cfg, err
	}
	if tradeIdx == dmsIdx {
		return cfg, fmt.Errorf("trade and DMS key indexes must be distinct (both are %d)", tradeIdx)
	}
	cfg.TradeIndex = tradeIdx
	cfg.DMSIndex = dmsIdx
	return cfg, nil
}

func parseAPIKeyIndex(env map[string]string, key, alt string) (uint8, error) {
	idxRaw := firstEnv(env, key, alt)
	if idxRaw == "" {
		return 0, fmt.Errorf("missing %s", key)
	}
	idx, err := strconv.ParseUint(idxRaw, 10, 8)
	if err != nil {
		return 0, fmt.Errorf("%s must be an integer 0-255", key)
	}
	// Reserved-index policy is also enforced by the Python adapter; refuse the same set here.
	if !allowedAPIKeyIndex(uint8(idx)) {
		return 0, fmt.Errorf("%s %d is reserved (allowed 4-156 or 158-254)", key, idx)
	}
	return uint8(idx), nil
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
