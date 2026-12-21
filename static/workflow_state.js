// Shared workflow state and the explicit runtime bridge for classic scripts.

const {
  VISIBLE_FLOW,
  normalizeVisibleStep,
  resolveProjectVisibleStep,
  visibleStepNumber,
  visibleStepLabel,
  getVisibleStepState,
  calculateVisibleProgress,
  isVisibleStepUnlocked,
  getDownstreamEditImpact,
  moveStep3ImageAssignment
} = PPTFlow;

function createWorkflowState() {
  return {
    currentProject: null,
    currentStep: 1,
    slides: [],
    step2PresentationPolicy: {},
    activeSlideIndex: 0,
    settings: {},
    subtitleSettings: null,
    subtitleFonts: [],
    storyboardTemplates: [],
    step2PromptTemplates: [],
    selectedStoryboardTemplateId: '',
    selectedStep2PromptTemplateId: '',
    step2PromptCreating: false,
    activeStep2PromptMode: 'script',
    step2ScriptPlan: null,
    step2VisualStale: false,
    step2VisualExists: false,
    step2WorkflowPending: false,
    step2Stage: 'script',
    // 当前合约的服务端 sha(CAS 保存用);项目切换时由 resetProjectScopedAsyncUi 复位,
    // 在此显式声明防止模块外动态挂载导致复位遗漏。
    step2ContractSha256: null,
    step3PromptSettings: null,
    storyboardAiRequirement: '',
    pendingStoryboardAiDraft: null,
    articleInputMode: 'article',
    step2BatchDeleteMode: false,
    step2DeleteSelection: new Set(),
    step2AutoSaveTimer: null,
    step5AutoSaveTimer: null,
    step5DraftRevision: 0,
    step5SavedRevision: 0,
    step5AutoSaveInFlight: false,
    step5AutoSavePromise: null,
    step6AutoSaveTimer: null,
    step6AutoSavePromise: null,
    canvasState: {
      boxes: [],
      selectedBoxIndex: -1,
      draggedBoxIndex: -1,
      draggedHandle: null,
      paintMode: false,
      paintingBoxIndex: -1,
      eraserMode: false,
      isPainting: false,
      currentStroke: null,
      brushSize: 36,
      eraserSize: 40,
      maskZoom: 1,
      maskZoomOriginX: 50,
      maskZoomOriginY: 50,
      maskPanX: 0,
      maskPanY: 0,
      maskFullscreen: false,
      semanticLoading: false,
      confirmingMasks: false,
      animationPreview: null,
      animationModalPreviewRaf: null,
      maskPreviewMode: 'mask',
      exactPreviewImage: null,
      exactPreviewSlideId: '',
      startX: 0,
      startY: 0,
      smartSelect: {
        active: false,
        boxIndex: -1,
        positive: [],
        negative: [],
        negativeMode: false,
        boxMode: false,
        bbox: null,
        draggingBox: false,
        dragStart: null,
        textPrompt: '',
        loading: false
      }
    }
  };
}

const state = createWorkflowState();

// Canvas geometry is carried by the project API. Existing projects did not
// persist it, so retain the proven 1920×1080 landscape fallback.
function getProjectCanvasGeometry(project = state.currentProject) {
  const canvas = project?.canvas || {};
  const width = Math.max(1, Number(canvas.width) || 1920);
  const height = Math.max(1, Number(canvas.height) || 1080);
  return {
    width,
    height,
    aspectRatio: `${width} / ${height}`,
    orientation: canvas.orientation || (height > width ? 'portrait' : 'landscape'),
  };
}

function projectFlowContext(project = state.currentProject) {
  const inWorkspace = Boolean(project?.id && project.id === state.currentProject?.id);
  const annotationStatus = { completed: 'confirmed', in_progress: 'editing', pending_reconfirmation: 'stale' };
  return {
    audioConfirmed: project?.audio_confirmed === true,
    digitalHumanState: inWorkspace ? window.DigitalHumanPanel?.getRailState?.(project.id) : null,
    // Only the current workspace owns these live optional-module flags.
    annotationsEnabled: inWorkspace && window.__annotationsEnabled === true,
    annotationModuleState: inWorkspace ? (window.__annotationModuleState || 'not_started')
      : (project?.annotation_module_state || annotationStatus[project?.step_status?.['10']] || 'not_started'),
  };
}

const PPTStudioRuntime = Object.freeze({
  state,
  projectFlowContext,
  getProjectCanvasGeometry,
  flow: Object.freeze({
    VISIBLE_FLOW,
    normalizeVisibleStep,
    resolveProjectVisibleStep,
    visibleStepNumber,
    visibleStepLabel,
    getVisibleStepState,
    calculateVisibleProgress,
    isVisibleStepUnlocked,
    getDownstreamEditImpact,
    moveStep3ImageAssignment,
  }),
});

window.PPTStudio = Object.assign(window.PPTStudio || {}, { runtime: PPTStudioRuntime });
