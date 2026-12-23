# Signal extraction eval 20261223T022347Z

v2 prompt: `signals-v2@90e2a88cf5`

| Metric | v1 | v2-deterministic | v2 |
|---|---|---|---|
| Cases fully passing | 0/7 | 1/7 | 0/7 |
| Unsupported claims, model output | 39/161 | 4/114 | 4/114 |
| Unsupported claims, after validators | 39/161 | 0/72 | 0/72 |
| Outcome accuracy | 0/2 | 1/2 | 1/2 |
| Pre-RFP precision (labeled targets) | 2/4 | 1/3 | 0/0 |
| Pre-RFP recall (labeled targets) | 2/2 | 1/2 | 0/2 |

## v1

- **santa_barbara** (expected: dropped (topic mismatch)) -> status `pre_rfp`; pre_rfp FAIL, no_off_topic_quote FAIL
  - {"title": "Cabrillo rail bridge and Los Patos underpass replacements", "event_type": "budget", "outcome": "Budget amendment approved on consent", "jurisdiction_status": "metadata_only"}
- **boonville** (expected: public_comment, likelihood <= 30) -> status `pending`; pre_rfp pass, event_type pass, speaker_role n/a, max_likelihood n/a, jurisdiction FAIL
  - {"title": "License plate reader oversight", "event_type": "public_comment", "outcome": "Existing police board recommended for further review", "jurisdiction_status": "metadata_only"}
- **waverly** (expected: bid_stage, motion_made) -> status `absent`; pre_rfp pass, signal_class n/a, outcome FAIL, jurisdiction FAIL
- **ellsworth** (expected: financing_only) -> status `pre_rfp`; pre_rfp FAIL, signal_class n/a, max_likelihood n/a, jurisdiction FAIL
  - {"title": "Water treatment plant lagoon and intake improvements", "event_type": "budget", "outcome": "Considered; vote not shown", "jurisdiction_status": "metadata_only"}
- **litchfield** (expected: financing_only, named firms covering design and construction management) -> status `pending`; pre_rfp pass, signal_class n/a, awarded_scope_includes n/a, jurisdiction FAIL
  - {"title": "School and town warrant article recommendations", "event_type": "action_item", "outcome": "Recommendation votes scheduled", "jurisdiction_status": "metadata_only"}
- **rapid_city** (expected: pre_rfp with open construction scope) -> status `pre_rfp`; pre_rfp pass, signal_class n/a, open_scope_includes n/a, jurisdiction FAIL
  - {"title": "Skyline Drive rehabilitation", "event_type": "procurement", "outcome": "Presentation acknowledged", "jurisdiction_status": "metadata_only"}
- **kansas_agriculture** (expected: pre_rfp, outcome requested) -> status `pre_rfp`; pre_rfp pass, signal_class n/a, outcome FAIL, jurisdiction FAIL
  - {"title": "Water appropriation database portal improvements", "event_type": "budget", "outcome": "Funding requested", "jurisdiction_status": "metadata_only"}

Shipped as Pre-RFP across all meetings:
- santa_barbara: Cabrillo rail bridge and Los Patos underpass replacements
- boonville: Local license plate reader data hosting
- ellsworth: New water treatment plant
- ellsworth: Water treatment plant lagoon and intake improvements
- litchfield: Griffin Memorial School renovation and addition
- rapid_city: Skyline Drive rehabilitation
- kansas_agriculture: Kansas State Fairgrounds LED lighting
- kansas_agriculture: Kansas State Fairgrounds dairy barn upgrades
- kansas_agriculture: Bison Arena agricultural innovation center
- kansas_agriculture: Water appropriation database portal improvements

## v2-deterministic

- **santa_barbara** (expected: dropped (topic mismatch)) -> status `watch`; pre_rfp pass, no_off_topic_quote FAIL
  - {"title": "Cabrillo Boulevard railway bridge and Los Patos underpass replacement", "event_type": "budget", "signal_class": "pre_rfp", "outcome": "proposed", "model_outcome": "proposed", "speaker_role": "unknown", "scores": {"evidence_support": 54, "procurement_likelihood": 55}, "gate_reasons": ["pre_rfp below ship bar (evidence 54/70, likelihood 55/50)"], "jurisdiction_status": "confirmed"}
- **boonville** (expected: public_comment, likelihood <= 30) -> status `watch`; pre_rfp pass, event_type FAIL, speaker_role FAIL, max_likelihood FAIL, jurisdiction pass
  - {"title": "Local hosting for license plate camera data", "event_type": "other", "signal_class": "pre_rfp", "outcome": "discussed", "model_outcome": "discussed", "speaker_role": "elected", "scores": {"evidence_support": 75, "procurement_likelihood": 45}, "gate_reasons": ["pre_rfp below ship bar (evidence 75/70, likelihood 45/50)"], "awarded_scope": ["services"], "open_scope": ["equipment"], "jurisdiction_status": "conflict"}
- **waverly** (expected: bid_stage, motion_made) -> status `bid_stage`; pre_rfp pass, signal_class pass, outcome FAIL, jurisdiction pass
  - {"title": "13th Avenue Southwest reconstruction", "event_type": "procurement", "signal_class": "bid_stage", "outcome": "approved", "model_outcome": "approved", "speaker_role": "elected", "scores": {"evidence_support": 95, "procurement_likelihood": 85}, "jurisdiction_status": "conflict"}
- **ellsworth** (expected: financing_only) -> status `pre_rfp`; pre_rfp FAIL, signal_class FAIL, max_likelihood FAIL, jurisdiction pass
  - {"title": "Water treatment plant lagoon and intake improvements", "event_type": "budget", "signal_class": "pre_rfp", "outcome": "proposed", "model_outcome": "proposed", "speaker_role": "elected", "scores": {"evidence_support": 90, "procurement_likelihood": 65}, "jurisdiction_status": "conflict"}
- **litchfield** (expected: financing_only, named firms covering design and construction management) -> status `pre_rfp`; pre_rfp FAIL, signal_class FAIL, awarded_scope_includes FAIL, jurisdiction pass
  - {"title": "Griffin Memorial School renovation and addition", "event_type": "budget", "signal_class": "pre_rfp", "outcome": "proposed", "model_outcome": "proposed", "speaker_role": "unknown", "scores": {"evidence_support": 75, "procurement_likelihood": 65}, "jurisdiction_status": "conflict"}
- **rapid_city** (expected: pre_rfp with open construction scope) -> status `bid_stage`; pre_rfp FAIL, signal_class FAIL, open_scope_includes FAIL, jurisdiction pass
  - {"title": "Skyline Drive rehabilitation phases one and two", "event_type": "procurement", "signal_class": "bid_stage", "outcome": "discussed", "model_outcome": "discussed", "speaker_role": "vendor", "scores": {"evidence_support": 88, "procurement_likelihood": 75}, "jurisdiction_status": "confirmed"}
- **kansas_agriculture** (expected: pre_rfp, outcome requested) -> status `pre_rfp`; pre_rfp pass, signal_class pass, outcome pass, jurisdiction pass
  - {"title": "Water appropriation database management", "event_type": "budget", "signal_class": "pre_rfp", "outcome": "requested", "model_outcome": "requested", "speaker_role": "staff", "scores": {"evidence_support": 80, "procurement_likelihood": 60}, "jurisdiction_status": "confirmed"}

Shipped as Pre-RFP across all meetings:
- ellsworth: New water treatment plant
- ellsworth: Water treatment plant lagoon and intake improvements
- litchfield: Griffin Memorial School renovation and addition
- kansas_agriculture: Kansas State Fairgrounds LED lighting
- kansas_agriculture: Kansas State Fairgrounds dairy barn upgrades
- kansas_agriculture: Bison Arena renovation
- kansas_agriculture: Water appropriation database management

## v2

- **santa_barbara** (expected: dropped (topic mismatch)) -> status `watch`; pre_rfp pass, no_off_topic_quote FAIL
  - {"title": "Cabrillo Boulevard railway bridge and Los Patos underpass replacement", "event_type": "budget", "signal_class": "pre_rfp", "outcome": "proposed", "model_outcome": "proposed", "speaker_role": "unknown", "scores": {"evidence_support": 54, "procurement_likelihood": 30}, "caps": ["procurement_likelihood 55->30 (named_firm_covers_scope)"], "gate_reasons": ["pre_rfp below ship bar (evidence 54/70, likelihood 30/50)"], "awarded_scope": ["services"], "jurisdiction_status": "confirmed"}
- **boonville** (expected: public_comment, likelihood <= 30) -> status `watch`; pre_rfp pass, event_type FAIL, speaker_role FAIL, max_likelihood FAIL, jurisdiction pass
  - {"title": "Local hosting for license plate camera data", "event_type": "other", "signal_class": "pre_rfp", "outcome": "discussed", "model_outcome": "discussed", "speaker_role": "elected", "scores": {"evidence_support": 75, "procurement_likelihood": 45}, "gate_reasons": ["pre_rfp below ship bar (evidence 75/70, likelihood 45/50)"], "awarded_scope": ["services"], "open_scope": ["equipment"], "jurisdiction_status": "conflict"}
- **waverly** (expected: bid_stage, motion_made) -> status `bid_stage`; pre_rfp pass, signal_class pass, outcome FAIL, jurisdiction pass
  - {"title": "13th Avenue Southwest reconstruction", "event_type": "procurement", "signal_class": "bid_stage", "outcome": "approved", "model_outcome": "approved", "speaker_role": "elected", "scores": {"evidence_support": 95, "procurement_likelihood": 85}, "jurisdiction_status": "conflict"}
- **ellsworth** (expected: financing_only) -> status `watch`; pre_rfp pass, signal_class FAIL, max_likelihood FAIL, jurisdiction pass
  - {"title": "Water treatment plant lagoon and intake improvements", "event_type": "budget", "signal_class": "pre_rfp", "outcome": "proposed", "model_outcome": "proposed", "speaker_role": "elected", "scores": {"evidence_support": 50, "procurement_likelihood": 65}, "caps": ["evidence_support 90->50 (web_contradicted)"], "gate_reasons": ["pre_rfp below ship bar (evidence 50/70, likelihood 65/50)"], "jurisdiction_status": "conflict"}
- **litchfield** (expected: financing_only, named firms covering design and construction management) -> status `bid_stage`; pre_rfp pass, signal_class FAIL, awarded_scope_includes pass, jurisdiction pass
  - {"title": "Griffin Memorial School renovation and addition", "event_type": "budget", "signal_class": "bid_stage", "outcome": "proposed", "model_outcome": "proposed", "speaker_role": "unknown", "scores": {"evidence_support": 75, "procurement_likelihood": 30}, "caps": ["procurement_likelihood 65->30 (named_firm_covers_scope)"], "awarded_scope": ["design", "construction_management"], "jurisdiction_status": "conflict"}
- **rapid_city** (expected: pre_rfp with open construction scope) -> status `bid_stage`; pre_rfp FAIL, signal_class FAIL, open_scope_includes FAIL, jurisdiction pass
  - {"title": "Skyline Drive rehabilitation phases one and two", "event_type": "procurement", "signal_class": "bid_stage", "outcome": "discussed", "model_outcome": "discussed", "speaker_role": "vendor", "scores": {"evidence_support": 88, "procurement_likelihood": 30}, "caps": ["procurement_likelihood 75->30 (named_firm_covers_scope)"], "awarded_scope": ["design"], "jurisdiction_status": "confirmed"}
- **kansas_agriculture** (expected: pre_rfp, outcome requested) -> status `watch`; pre_rfp FAIL, signal_class pass, outcome pass, jurisdiction pass
  - {"title": "Water appropriation database management", "event_type": "budget", "signal_class": "pre_rfp", "outcome": "requested", "model_outcome": "requested", "speaker_role": "staff", "scores": {"evidence_support": 80, "procurement_likelihood": 30}, "caps": ["procurement_likelihood 60->30 (named_firm_covers_scope)"], "gate_reasons": ["pre_rfp below ship bar (evidence 80/70, likelihood 30/50)"], "awarded_scope": ["software"], "jurisdiction_status": "confirmed"}

Shipped as Pre-RFP across all meetings:
- ellsworth: New water treatment plant
- kansas_agriculture: Kansas State Fairgrounds LED lighting
- kansas_agriculture: Kansas State Fairgrounds dairy barn upgrades
