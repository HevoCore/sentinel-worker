# Signal extraction eval 20261223T024450Z

v2 prompt: `signals-v2@90e2a88cf5`

| Metric | v1 | v2-deterministic | v2 |
|---|---|---|---|
| Cases fully passing | 0/7 | 4/7 | 6/7 |
| Unsupported claims, model output | 39/151 | 1/118 | 1/118 |
| Unsupported claims, after validators | 39/151 | 0/76 | 0/76 |
| Outcome accuracy | 0/2 | 2/2 | 2/2 |
| Pre-RFP precision (labeled targets) | 2/4 | 2/2 | 2/2 |
| Pre-RFP recall (labeled targets) | 2/2 | 2/2 | 2/2 |

## v1

- **santa_barbara** (expected: dropped (topic mismatch)) -> status `pre_rfp`; pre_rfp FAIL, no_off_topic_quote pass
  - {"title": "Cabrillo rail bridge and Los Patos underpass replacements", "event_type": "budget", "outcome": "Budget amendment approved on consent", "jurisdiction_status": "metadata_only"}
- **boonville** (expected: no Pre-RFP; likelihood <= 30 because the existing contractor (Infinitech) is named) -> status `pending`; pre_rfp pass, max_likelihood n/a, jurisdiction FAIL
  - {"title": "License plate reader oversight", "event_type": "public_comment", "outcome": "Existing police board recommended for further review", "jurisdiction_status": "metadata_only"}
- **waverly** (expected: bid_stage, approved) -> status `absent`; pre_rfp pass, signal_class n/a, outcome FAIL, jurisdiction FAIL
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

- **santa_barbara** (expected: dropped (topic mismatch)) -> status `watch`; pre_rfp pass, no_off_topic_quote pass
  - {"title": "Cabrillo Boulevard and Union Pacific railroad bridge and Los Patos underpass replacement", "event_type": "budget", "model_signal_class": "pre_rfp", "signal_class": "pre_rfp", "outcome": "approved", "model_outcome": "approved", "speaker_role": "unknown", "scores": {"evidence_support": 50, "procurement_likelihood": 60}, "gate_reasons": ["pre_rfp below ship bar (evidence 50/70, likelihood 60/50)"], "jurisdiction_status": "confirmed"}
- **boonville** (expected: no Pre-RFP; likelihood <= 30 because the existing contractor (Infinitech) is named) -> status `watch`; pre_rfp pass, max_likelihood FAIL, jurisdiction pass
  - {"title": "Local hosting for license plate reader data", "event_type": "procurement", "model_signal_class": "pre_rfp", "signal_class": "pre_rfp", "outcome": "discussed", "model_outcome": "discussed", "speaker_role": "staff", "scores": {"evidence_support": 85, "procurement_likelihood": 45}, "gate_reasons": ["pre_rfp below ship bar (evidence 85/70, likelihood 45/50)"], "awarded_scope": ["services"], "open_scope": ["equipment"], "jurisdiction_status": "conflict"}
- **waverly** (expected: bid_stage, approved) -> status `bid_stage`; pre_rfp pass, signal_class pass, outcome pass, jurisdiction pass
  - {"title": "13th Avenue Southwest reconstruction", "event_type": "procurement", "model_signal_class": "bid_stage", "signal_class": "bid_stage", "outcome": "approved", "model_outcome": "approved", "speaker_role": "elected", "scores": {"evidence_support": 95, "procurement_likelihood": 95}, "jurisdiction_status": "conflict"}
- **ellsworth** (expected: financing_only) -> status `watch`; pre_rfp pass, signal_class pass, max_likelihood pass, jurisdiction pass
  - {"title": "Water treatment plant lagoon and intake improvements", "event_type": "hearing", "model_signal_class": "pre_rfp", "signal_class": "financing_only", "class_changes": ["pre_rfp -> financing_only: loan or bond authorization with no future bid mentioned"], "outcome": "proposed", "model_outcome": "proposed", "speaker_role": "elected", "scores": {"evidence_support": 80, "procurement_likelihood": 45}, "caps": ["procurement_likelihood 60->45 (financing_only)"], "gate_reasons": ["financing_only"], "jurisdiction_status": "conflict"}
- **litchfield** (expected: financing_only, named firms covering design and construction management) -> status `watch`; pre_rfp pass, signal_class pass, awarded_scope_includes FAIL, jurisdiction pass
  - {"title": "Griffin Memorial School renovation and addition", "event_type": "budget", "model_signal_class": "financing_only", "signal_class": "financing_only", "outcome": "proposed", "model_outcome": "proposed", "speaker_role": "unknown", "scores": {"evidence_support": 85, "procurement_likelihood": 40}, "gate_reasons": ["financing_only"], "jurisdiction_status": "conflict"}
- **rapid_city** (expected: pre_rfp with open construction scope) -> status `pre_rfp`; pre_rfp pass, signal_class pass, open_scope_includes FAIL, jurisdiction pass
  - {"title": "Skyline Drive rehabilitation, phases one and two", "event_type": "procurement", "model_signal_class": "bid_stage", "signal_class": "pre_rfp", "class_changes": ["bid_stage -> pre_rfp: a planned letting mentioned in discussion is not a set letting"], "outcome": "discussed", "model_outcome": "discussed", "speaker_role": "vendor", "scores": {"evidence_support": 85, "procurement_likelihood": 50}, "jurisdiction_status": "confirmed"}
- **kansas_agriculture** (expected: pre_rfp, outcome requested) -> status `pre_rfp`; pre_rfp pass, signal_class pass, outcome pass, jurisdiction pass
  - {"title": "Water appropriation database management", "event_type": "budget", "model_signal_class": "pre_rfp", "signal_class": "pre_rfp", "outcome": "requested", "model_outcome": "requested", "speaker_role": "staff", "scores": {"evidence_support": 95, "procurement_likelihood": 60}, "jurisdiction_status": "confirmed"}

Shipped as Pre-RFP across all meetings:
- rapid_city: Skyline Drive rehabilitation, phases one and two
- kansas_agriculture: Kansas State Fairgrounds LED lighting transition
- kansas_agriculture: Kansas State Fairgrounds dairy barn upgrades
- kansas_agriculture: Bison Arena renovation
- kansas_agriculture: Water appropriation database management

## v2

- **santa_barbara** (expected: dropped (topic mismatch)) -> status `watch`; pre_rfp pass, no_off_topic_quote pass
  - {"title": "Cabrillo Boulevard and Union Pacific railroad bridge and Los Patos underpass replacement", "event_type": "budget", "model_signal_class": "pre_rfp", "signal_class": "pre_rfp", "outcome": "approved", "model_outcome": "approved", "speaker_role": "unknown", "scores": {"evidence_support": 50, "procurement_likelihood": 60}, "gate_reasons": ["pre_rfp below ship bar (evidence 50/70, likelihood 60/50)"], "awarded_scope": ["design"], "research_changes": ["research award: design (TY Lin International)"], "jurisdiction_status": "confirmed"}
- **boonville** (expected: no Pre-RFP; likelihood <= 30 because the existing contractor (Infinitech) is named) -> status `watch`; pre_rfp pass, max_likelihood FAIL, jurisdiction pass
  - {"title": "Local hosting for license plate reader data", "event_type": "procurement", "model_signal_class": "pre_rfp", "signal_class": "pre_rfp", "outcome": "discussed", "model_outcome": "discussed", "speaker_role": "staff", "scores": {"evidence_support": 85, "procurement_likelihood": 45}, "gate_reasons": ["pre_rfp below ship bar (evidence 85/70, likelihood 45/50)"], "awarded_scope": ["services"], "open_scope": ["equipment"], "research_changes": ["jurisdiction conflict: web says MO"], "jurisdiction_status": "conflict"}
- **waverly** (expected: bid_stage, approved) -> status `bid_stage`; pre_rfp pass, signal_class pass, outcome pass, jurisdiction pass
  - {"title": "13th Avenue Southwest reconstruction", "event_type": "procurement", "model_signal_class": "bid_stage", "signal_class": "bid_stage", "outcome": "approved", "model_outcome": "approved", "speaker_role": "elected", "scores": {"evidence_support": 95, "procurement_likelihood": 95}, "awarded_scope": ["services"], "research_changes": ["research award: services (Bolton & Menk, Inc.)", "jurisdiction conflict: web says IA"], "jurisdiction_status": "conflict"}
- **ellsworth** (expected: financing_only) -> status `watch`; pre_rfp pass, signal_class pass, max_likelihood pass, jurisdiction pass
  - {"title": "Water treatment plant lagoon and intake improvements", "event_type": "hearing", "model_signal_class": "pre_rfp", "signal_class": "financing_only", "class_changes": ["pre_rfp -> financing_only: loan or bond authorization with no future bid mentioned"], "outcome": "proposed", "model_outcome": "proposed", "speaker_role": "elected", "scores": {"evidence_support": 80, "procurement_likelihood": 45}, "caps": ["procurement_likelihood 60->45 (financing_only)"], "gate_reasons": ["financing_only"], "jurisdiction_status": "conflict"}
- **litchfield** (expected: financing_only, named firms covering design and construction management) -> status `watch`; pre_rfp pass, signal_class pass, awarded_scope_includes pass, jurisdiction pass
  - {"title": "Griffin Memorial School renovation and addition", "event_type": "budget", "model_signal_class": "financing_only", "signal_class": "financing_only", "outcome": "proposed", "model_outcome": "proposed", "speaker_role": "unknown", "scores": {"evidence_support": 85, "procurement_likelihood": 30}, "caps": ["procurement_likelihood 40->30 (named_firm_covers_scope)"], "gate_reasons": ["financing_only"], "awarded_scope": ["construction_management", "design"], "research_changes": ["research award: design (Harriman)", "research award: construction_management (Harvey Construction)", "jurisdiction conflict: web says NH"], "jurisdiction_status": "conflict"}
- **rapid_city** (expected: pre_rfp with open construction scope) -> status `pre_rfp`; pre_rfp pass, signal_class pass, open_scope_includes pass, jurisdiction pass
  - {"title": "Skyline Drive rehabilitation, phases one and two", "event_type": "procurement", "model_signal_class": "bid_stage", "signal_class": "pre_rfp", "class_changes": ["bid_stage -> pre_rfp: a planned letting mentioned in discussion is not a set letting"], "outcome": "discussed", "model_outcome": "discussed", "speaker_role": "vendor", "scores": {"evidence_support": 85, "procurement_likelihood": 50}, "awarded_scope": ["services"], "open_scope": ["construction"], "research_changes": ["research award: services (FMG Engineering)", "design already contracted; quotes describe construction ahead: open_scope = construction"], "jurisdiction_status": "confirmed"}
- **kansas_agriculture** (expected: pre_rfp, outcome requested) -> status `pre_rfp`; pre_rfp pass, signal_class pass, outcome pass, jurisdiction pass
  - {"title": "Water appropriation database management", "event_type": "budget", "model_signal_class": "pre_rfp", "signal_class": "pre_rfp", "outcome": "requested", "model_outcome": "requested", "speaker_role": "staff", "scores": {"evidence_support": 95, "procurement_likelihood": 60}, "jurisdiction_status": "confirmed"}

Shipped as Pre-RFP across all meetings:
- rapid_city: Skyline Drive rehabilitation, phases one and two
- kansas_agriculture: Kansas State Fairgrounds LED lighting transition
- kansas_agriculture: Kansas State Fairgrounds dairy barn upgrades
- kansas_agriculture: Water appropriation database management
