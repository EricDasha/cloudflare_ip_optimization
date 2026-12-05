package main

import "testing"

// 配额闸的核心保证：截断只砍尾部，顺序不能动。
// shortlist 是按 TLS RTT 排好序的，一旦截断打乱了顺序，
// 留下的就不是「最好的 N 个」而是「随机的 N 个」。
func TestCapCandidatesKeepsHeadOrder(t *testing.T) {
	ips := []string{"a", "b", "c", "d", "e"}
	kept, dropped := capCandidates(ips, 3)
	if dropped != 2 {
		t.Fatalf("dropped = %d, want 2", dropped)
	}
	if len(kept) != 3 {
		t.Fatalf("kept = %v, want 3 个", kept)
	}
	for i, want := range []string{"a", "b", "c"} {
		if kept[i] != want {
			t.Fatalf("kept[%d] = %q, want %q", i, kept[i], want)
		}
	}
}

// 0 表示不限：默认不配置时必须与改动前完全一致。
func TestCapCandidatesZeroMeansUnlimited(t *testing.T) {
	ips := []string{"a", "b", "c"}
	kept, dropped := capCandidates(ips, 0)
	if dropped != 0 || len(kept) != 3 {
		t.Fatalf("cap=0 应原样返回，得到 kept=%v dropped=%d", kept, dropped)
	}
}

// 上限大于候选数时不能凭空造出 dropped。
func TestCapCandidatesNoDropWhenUnderLimit(t *testing.T) {
	kept, dropped := capCandidates([]string{"a"}, 10)
	if dropped != 0 || len(kept) != 1 {
		t.Fatalf("未超限不应截断: kept=%v dropped=%d", kept, dropped)
	}
}

// 负数与超界的处理：负数当 0（不限），超界钳到硬上限。
func TestClampCandidateCap(t *testing.T) {
	cases := []struct{ in, want int }{
		{-5, 0},
		{0, 0},
		{20, 20},
		{wsMaxHardLimit, wsMaxHardLimit},
		{wsMaxHardLimit + 100, wsMaxHardLimit},
	}
	for _, c := range cases {
		if got := clampCandidateCap(c.in); got != c.want {
			t.Fatalf("clampCandidateCap(%d) = %d, want %d", c.in, got, c.want)
		}
	}
}

// 订阅考试的取样必须无偏：固定取头部会让排在第 N+1 名的候选永远考不上，
// 它的成绩永远是空白。滚动窗口连续几轮必须把全部候选覆盖一遍。
func TestWindowCandidatesCoversAllOverRounds(t *testing.T) {
	ips := []string{"0", "1", "2", "3", "4", "5", "6", "7", "8", "9"}
	subscriptionWSCursor.Store(0)

	seen := map[string]int{}
	rounds := 0
	for len(seen) < len(ips) && rounds < 10 {
		for _, ip := range windowCandidates(ips, 4) {
			seen[ip]++
		}
		rounds++
	}
	if len(seen) != len(ips) {
		t.Fatalf("%d 轮后只覆盖了 %d/%d 个候选: %v", rounds, len(seen), len(ips), seen)
	}
	for ip, n := range seen {
		if n > 1 && rounds*4 <= len(ips) {
			t.Fatalf("候选 %s 在覆盖完成前被重复抽取 %d 次", ip, n)
		}
	}
}

// 每轮取的数量不能变：滚动只换起点，不换预算。
func TestWindowCandidatesKeepsBudget(t *testing.T) {
	ips := []string{"a", "b", "c", "d", "e", "f", "g"}
	subscriptionWSCursor.Store(0)
	for i := 0; i < 5; i++ {
		if got := windowCandidates(ips, 3); len(got) != 3 {
			t.Fatalf("第 %d 轮取了 %d 个，应为 3", i, len(got))
		}
	}
}

// 不超限时原样返回，且不能推进游标（否则小池子会被无谓地旋转）。
func TestWindowCandidatesPassthrough(t *testing.T) {
	subscriptionWSCursor.Store(0)
	ips := []string{"a", "b"}
	if got := windowCandidates(ips, 0); len(got) != 2 {
		t.Fatalf("max=0 应原样返回，得到 %v", got)
	}
	if got := windowCandidates(ips, 5); len(got) != 2 {
		t.Fatalf("未超限应原样返回，得到 %v", got)
	}
	if subscriptionWSCursor.Load() != 0 {
		t.Fatalf("透传路径不应推进游标，当前 %d", subscriptionWSCursor.Load())
	}
}

// 两个开关互相独立：漏斗的闸不能顺手把订阅考试也闸了。
func TestWSBudgetEnvKnobsAreIndependent(t *testing.T) {
	t.Setenv("PROXY_WS_MAX_CANDIDATES", "15")
	t.Setenv("PROXY_SUBSCRIPTION_WS_MAX", "7")
	if got := wsMaxCandidates(); got != 15 {
		t.Fatalf("wsMaxCandidates = %d, want 15", got)
	}
	if got := subscriptionWSMaxCandidates(); got != 7 {
		t.Fatalf("subscriptionWSMaxCandidates = %d, want 7", got)
	}
}

// 未配置时两个闸都必须是「不限」，否则升级即改变行为。
func TestWSBudgetDefaultsAreUnlimited(t *testing.T) {
	t.Setenv("PROXY_WS_MAX_CANDIDATES", "")
	t.Setenv("PROXY_SUBSCRIPTION_WS_MAX", "")
	if got := wsMaxCandidates(); got != 0 {
		t.Fatalf("wsMaxCandidates 默认应为 0（不限），得到 %d", got)
	}
	if got := subscriptionWSMaxCandidates(); got != 0 {
		t.Fatalf("subscriptionWSMaxCandidates 默认应为 0（不限），得到 %d", got)
	}
}
