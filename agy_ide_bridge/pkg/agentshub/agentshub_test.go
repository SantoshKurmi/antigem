package agentshub

import "testing"

func TestCleanProviderID(t *testing.T) {
	cases := map[string]string{
		"  Acme Corp ": "acmecorp",
		"openai-gpt":   "openai-gpt",
		"a":            "a",
		"!!!":          "",
	}
	for in, want := range cases {
		if got := cleanProviderID(in); got != want {
			t.Errorf("cleanProviderID(%q) = %q, want %q", in, got, want)
		}
	}
}

func TestCleanUserTextDropsExpansion(t *testing.T) {
	in := `<antigem-expansion command="">
[AntiGem agent memory]
junk
</antigem-expansion>
hello there`
	want := "hello there"
	if got := cleanUserText(in); got != want {
		t.Errorf("cleanUserText left %q", got)
	}
}
