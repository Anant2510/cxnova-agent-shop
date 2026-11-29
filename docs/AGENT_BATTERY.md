# Agent battery: results

110 of 110 agents pass all of their trials (1732 of 1732 trials). Made by `caf agents certify`; what each trial does is in `src/caf/certify.py` and `docs/AGENT_QUALITY.md`.

No live model was called: the model trials use a scripted model that misbehaves on purpose, every other trial the offline model that answers from this layer's own samples.

| Pack | Agents | Pass every trial | Trials | Failed trials |
|---|---|---|---|---|
| blueprint | 28 | 28 | 421 | 0 |
| sdlc_factory | 51 | 51 | 843 | 0 |
| campaign_studio | 18 | 18 | 291 | 0 |
| intellisight | 5 | 5 | 80 | 0 |
| voyagerai | 8 | 8 | 97 | 0 |

## Every agent

| Agent | Pack | Trials | Result |
|---|---|---|---|
| `campaign_brief_generation` | blueprint | 16 | pass |
| `keyword_research` | blueprint | 16 | pass |
| `competitive_insights` | blueprint | 15 | pass |
| `utm_generation` | blueprint | 8 | pass |
| `email_creation` | blueprint | 16 | pass |
| `blog_post_creation` | blueprint | 16 | pass |
| `linkedin_inmail_copy` | blueprint | 16 | pass |
| `content_adaptation` | blueprint | 16 | pass |
| `webinar_followup_email` | blueprint | 16 | pass |
| `industry_marketing` | blueprint | 16 | pass |
| `press_release_creation` | blueprint | 16 | pass |
| `quote_extraction` | blueprint | 15 | pass |
| `qr_code_generation` | blueprint | 7 | pass |
| `content_summary` | blueprint | 15 | pass |
| `geo_recommendations` | blueprint | 16 | pass |
| `technical_seo_recommendations` | blueprint | 15 | pass |
| `ga4_traffic_report` | blueprint | 15 | pass |
| `web_accessibility_evaluation` | blueprint | 15 | pass |
| `heatmap_analysis` | blueprint | 16 | pass |
| `content_model_creation` | blueprint | 15 | pass |
| `content_translation` | blueprint | 16 | pass |
| `experiment_ideation` | blueprint | 16 | pass |
| `experiment_planning` | blueprint | 16 | pass |
| `variation_development` | blueprint | 16 | pass |
| `experiment_review` | blueprint | 15 | pass |
| `experiment_summary` | blueprint | 15 | pass |
| `exploration_generation` | blueprint | 16 | pass |
| `chart_summary` | blueprint | 15 | pass |
| `sdlc_front_velocity` | sdlc_factory | 16 | pass |
| `sdlc_design_velocity` | sdlc_factory | 18 | pass |
| `sdlc_app_velocity` | sdlc_factory | 16 | pass |
| `sdlc_intellisight` | sdlc_factory | 17 | pass |
| `sdlc_site_auditor` | sdlc_factory | 16 | pass |
| `sdlc_brand_auditor` | sdlc_factory | 16 | pass |
| `sdlc_quality_digital_workers` | sdlc_factory | 18 | pass |
| `sdlc_blueswan` | sdlc_factory | 18 | pass |
| `sdlc_accessibility_validator` | sdlc_factory | 17 | pass |
| `sdlc_localization_validator` | sdlc_factory | 16 | pass |
| `sdlc_xtender` | sdlc_factory | 16 | pass |
| `sdlc_xops` | sdlc_factory | 16 | pass |
| `sdlc_migrate_dxp` | sdlc_factory | 16 | pass |
| `sdlc_devops_runbook` | sdlc_factory | 17 | pass |
| `sdlc_sitecore_brief_generator` | sdlc_factory | 16 | pass |
| `sdlc_sitecore_researcher` | sdlc_factory | 16 | pass |
| `sdlc_sitecore_strategy` | sdlc_factory | 16 | pass |
| `sdlc_sitecore_competitor_analyzer` | sdlc_factory | 16 | pass |
| `sdlc_sitecore_audience_summary` | sdlc_factory | 16 | pass |
| `sdlc_sitecore_market_signals` | sdlc_factory | 16 | pass |
| `sdlc_sitecore_persona_auditor` | sdlc_factory | 16 | pass |
| `sdlc_sitecore_design_studio` | sdlc_factory | 17 | pass |
| `sdlc_sitecore_structured_extractor` | sdlc_factory | 16 | pass |
| `sdlc_sitecore_marketer_mcp` | sdlc_factory | 18 | pass |
| `sdlc_sitecore_validate_accessibility` | sdlc_factory | 17 | pass |
| `sdlc_sitecore_validate_page` | sdlc_factory | 17 | pass |
| `sdlc_sitecore_performance` | sdlc_factory | 18 | pass |
| `sdlc_sitecore_translator` | sdlc_factory | 16 | pass |
| `sdlc_sitecore_content_generator` | sdlc_factory | 16 | pass |
| `sdlc_sitecore_forms` | sdlc_factory | 17 | pass |
| `sdlc_sitecore_app_studio` | sdlc_factory | 17 | pass |
| `sdlc_sitecore_cloud_sdk` | sdlc_factory | 17 | pass |
| `sdlc_sitecore_deploy_api` | sdlc_factory | 17 | pass |
| `sdlc_sitecore_publishing_api` | sdlc_factory | 18 | pass |
| `sdlc_factory_nfr_spec` | sdlc_factory | 16 | pass |
| `sdlc_factory_unit_test` | sdlc_factory | 17 | pass |
| `sdlc_factory_test_case_drafter` | sdlc_factory | 16 | pass |
| `sdlc_factory_pipeline_quality` | sdlc_factory | 16 | pass |
| `sdlc_factory_asana_sync` | sdlc_factory | 17 | pass |
| `sdlc_factory_test_reviewer` | sdlc_factory | 16 | pass |
| `sdlc_factory_test_strategy` | sdlc_factory | 16 | pass |
| `sdlc_factory_automation_planner` | sdlc_factory | 16 | pass |
| `sdlc_factory_automation_scripter` | sdlc_factory | 16 | pass |
| `sdlc_factory_perf_test` | sdlc_factory | 17 | pass |
| `sdlc_factory_vuln_scan` | sdlc_factory | 17 | pass |
| `sdlc_factory_defect_logger` | sdlc_factory | 17 | pass |
| `sdlc_factory_code_reviewer` | sdlc_factory | 16 | pass |
| `sdlc_factory_tracking_implementer` | sdlc_factory | 16 | pass |
| `sdlc_factory_onetrust_classifier` | sdlc_factory | 16 | pass |
| `sdlc_factory_evaluator` | sdlc_factory | 16 | pass |
| `sdlc_factory_tool_smith` | sdlc_factory | 16 | pass |
| `cs_market_insight` | campaign_studio | 16 | pass |
| `cs_measurement` | campaign_studio | 16 | pass |
| `cs_brief_intake` | campaign_studio | 16 | pass |
| `cs_taxonomy_reuse` | campaign_studio | 16 | pass |
| `cs_routing` | campaign_studio | 16 | pass |
| `cs_foresight_history` | campaign_studio | 16 | pass |
| `cs_foresight_persona` | campaign_studio | 16 | pass |
| `cs_foresight_evaluation` | campaign_studio | 16 | pass |
| `cs_foresight_research` | campaign_studio | 16 | pass |
| `cs_xtender_variants` | campaign_studio | 16 | pass |
| `cs_compliance_check` | campaign_studio | 16 | pass |
| `cs_legal_market_rules` | campaign_studio | 16 | pass |
| `cs_legal_hq_code` | campaign_studio | 16 | pass |
| `cs_legal_claims` | campaign_studio | 16 | pass |
| `cs_design_velocity_check` | campaign_studio | 16 | pass |
| `cs_consent_identity` | campaign_studio | 17 | pass |
| `cs_adobe_publish` | campaign_studio | 17 | pass |
| `cs_adobe_send` | campaign_studio | 17 | pass |
| `is_data_interpreter` | intellisight | 16 | pass |
| `is_analytics_engine` | intellisight | 16 | pass |
| `is_custom_report` | intellisight | 16 | pass |
| `is_recommendations` | intellisight | 16 | pass |
| `is_analytics_chat` | intellisight | 16 | pass |
| `vai_data_ingestion` | voyagerai | 8 | pass |
| `vai_data_modelling` | voyagerai | 8 | pass |
| `vai_identity_stitching` | voyagerai | 8 | pass |
| `vai_predictive_propensity` | voyagerai | 8 | pass |
| `vai_personalization` | voyagerai | 16 | pass |
| `vai_content_generation` | voyagerai | 16 | pass |
| `vai_omnichannel_activation` | voyagerai | 17 | pass |
| `vai_continuous_feedback` | voyagerai | 16 | pass |
