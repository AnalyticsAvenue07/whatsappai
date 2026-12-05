import pytest
from app.services.conversation_policy import StageNormalizer, ConvStage
from app.services.agent_state import create_initial_state

def test_stage_normalizer_accepts_legacy_checkpoint_phases():
    assert StageNormalizer.normalize('CURRICULUM_PHASE_1') == ConvStage.INTEREST
    assert StageNormalizer.normalize('CURRICULUM_PHASE_2') == ConvStage.INTEREST
    assert StageNormalizer.normalize('CURRICULUM_PHASE_3') == ConvStage.INTEREST
    assert StageNormalizer.normalize('PROGRAM_SYNTHESIS') == ConvStage.INTEREST
    assert StageNormalizer.normalize('MENTOR_DISCUSSION') == ConvStage.INTEREST
    assert StageNormalizer.normalize('PROJECT_DISCUSSION') == ConvStage.INTEREST

def test_agent_state_decouples_funnel_and_dialogue_phase():
    state = create_initial_state(lead_id=1, phone='+919876543210', request_id='req_test', raw_message='yes')
    state['funnel_stage'] = 'interest'
    state['dialogue_phase'] = 'CURRICULUM_PHASE_2'
    state['conversation_stage'] = StageNormalizer.normalize(state['funnel_stage']).value
    
    assert state['conversation_stage'] == 'interest'
    assert state['dialogue_phase'] == 'CURRICULUM_PHASE_2'