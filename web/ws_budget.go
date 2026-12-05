package main

import "sync/atomic"

// ============================================================================
// WS 阶段预算（Workers 请求配额闸）
// ============================================================================
//
// 由来：2026-11-24 查 Workers 面板，发现每天 12 万次请求里约 6.3 万是自家探针打的。
// 其中最大的一笔是「WS 精筛」——每个候选无条件敲 3 次握手（PROXY_WS_PROBES 默认 3），
// 而这些握手打的就是自己的 Worker，每一次都吃免费版 10 万/日 的配额。
//
// 关键认识：WS 握手验证的是「这个 IP 到 CF 边缘能不能开 WS」，其中
//   - 「到边缘通不通」由 IP 链路决定（TLS 预筛已经免费测过，见 scanProxyIPs）；
//   - 「WS 能不能开」由 Worker 自己的 path/协议决定，对所有 IP 是同一个答案。
// 所以对几百个候选逐个敲三遍，买到的信息极少，付出的配额极多。
//
// 这两道闸把「敲谁」和「敲几下」降到与产出匹配的量级：
//   - PROXY_WS_MAX_CANDIDATES：漏斗 WS 阶段最多敲多少个（0 = 不限，保持旧行为）
//   - PROXY_SUBSCRIPTION_WS_MAX：订阅源考试 WS 阶段最多敲多少个（0 = 不限）
//
// 默认 0（不限）是刻意的：不配置就与改动前完全一致，行为变化必须显式打开。

import "log"

const (
	// wsMaxDefault 漏斗 WS 阶段默认上限。0 表示不限制。
	wsMaxDefault = 0
	// subWSMaxDefault 订阅源考试 WS 阶段默认上限。0 表示不限制。
	subWSMaxDefault = 0
	// 上限的硬边界：再多也不该超过这个数，否则等同于没设。
	wsMaxHardLimit = 500
)

// wsMaxCandidates 漏斗 WS 阶段每轮最多敲几个候选。
func wsMaxCandidates() int {
	return clampCandidateCap(envInt("PROXY_WS_MAX_CANDIDATES", wsMaxDefault))
}

// subscriptionWSMaxCandidates 订阅源考试 WS 阶段每轮最多敲几个候选。
func subscriptionWSMaxCandidates() int {
	return clampCandidateCap(envInt("PROXY_SUBSCRIPTION_WS_MAX", subWSMaxDefault))
}

func clampCandidateCap(n int) int {
	if n < 0 {
		return 0
	}
	if n > wsMaxHardLimit {
		return wsMaxHardLimit
	}
	return n
}

// capCandidates 按上限截断候选列表，返回截断后的列表与实际省下的个数。
// cap <= 0 或列表本就不超限时原样返回，调用方可用 dropped 决定是否打日志。
func capCandidates(ips []string, max int) (kept []string, dropped int) {
	if max <= 0 || len(ips) <= max {
		return ips, 0
	}
	return ips[:max], len(ips) - max
}

// subscriptionWSCursor 是订阅考试的取样游标。
var subscriptionWSCursor atomic.Uint64

// windowCandidates 按轮次滚动取窗口，而不是永远取头部。
//
// 差别在于「取样是否有偏」：漏斗换池每轮都会重新按 RTT 排 995 个候选，
// 名次本来就在漂；订阅考试的候选是按「到期」捞的，同一批里 RTT 稳定排第
// N+1 名的那一个，永远轮不到考试——它的成绩就永远是空白，库存里一直挂着
// pending 却从不产生证据。滚动窗口让每轮从上次停下的位置继续取，N 轮覆盖
// 全部候选，请求数一分不多。
func windowCandidates(ips []string, max int) []string {
	if max <= 0 || len(ips) <= max {
		return ips
	}
	start := int(subscriptionWSCursor.Add(uint64(max))-uint64(max)) % len(ips)
	out := make([]string, 0, max)
	for i := 0; i < max; i++ {
		out = append(out, ips[(start+i)%len(ips)])
	}
	return out
}

// logWSCap 把被闸掉的候选数记进日志。配额闸如果静默生效，排查时
// 会误以为「候选变少了」，所以每次截断都留一行，并写清是哪个开关在起作用。
func logWSCap(stage, knob string, kept, dropped int) {
	if dropped <= 0 {
		return
	}
	log.Printf("%s: WS 阶段按配额闸只敲前 %d 个，另有 %d 个候选本轮跳过（%s）", stage, kept, dropped, knob)
}
