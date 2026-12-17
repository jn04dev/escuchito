// The speakers feature's words in English (L19): the reader's speaker row and turn actions,
// Voices to name and People on the home screen.
export default {
  // The row of a recording with no speaker chips: one plain line (SPK-1, SPK-13, L11 row 8).
  failed: 'Speakers unavailable.',
  retry: 'Retry',
  notKept: 'Speakers unavailable: the audio of a part could not be kept.',
  pending: 'Telling the speakers apart…',
  tooShort: 'Too little speech to tell the speakers apart.',
  noAudio: 'No speakers: the audio of this recording was not kept.',
  expired: 'No speakers: the audio expired before the speakers were labelled.',
  notYet: 'The speakers are labelled once the audio is kept.',
  noneFound: 'No speakers were found in this recording.',

  // The chips of a labelled recording (UI-6, SPK-2).
  speakers: 'Speakers',
  speaker: 'Speaker {number}',
  seconds: '{count} s',
  minutes: '{count} min',

  // A speaker's clip (SPK-5).
  playClip: 'Play the clip of {speaker}',
  stopClip: 'Stop the clip of {speaker}',
  noClip: 'No clip yet for {speaker}',
  clipFailed: 'The clip of {speaker} could not be played.',

  // Naming a speaker (SPK-6, SPK-7).
  actionsFor: 'Actions for {speaker}',
  nameSpeaker: 'Name…',
  changeName: 'Change name…',
  nameFor: 'Name for {speaker}',
  namePlaceholder: 'Type a name',
  knownNames: 'Known names',
  save: 'Save',
  cancel: 'Cancel',
  nameEmpty: 'Type a name first.',

  // Remove a name, merge, and Undo (SPK-7).
  removeName: 'Remove name',
  sameAs: 'Same person as {speaker}',
  undo: 'Undo',
  undoName: 'Undo naming',
  undoUnname: 'Undo removing the name',
  undoMerge: 'Undo merge',
  undoMove: 'Undo move',
  undoDismiss: 'Undo dismissal',
  undoAnswer: 'Undo answer',

  // A name suggestion (SPK-10).
  soundsLike: 'Sounds like {name}',
  yes: 'Yes',
  notThem: 'Not them',

  // An auto-matched speaker (v1.3, Settings: Auto-match voices I know well).
  autoMatched: 'Auto-matched',
  autoMatchedHint: 'Escuchito named this voice by itself because it closely matches this person\'s saved voice. Undo if it is someone else.',
  autoUndo: 'Undo',
  autoKeep: 'Keep',
  undoAutoUndo: 'Undo removing the match',
  undoAutoKeep: 'Undo keeping the match',

  // Moving a turn (SPK-7).
  moveTurn: 'Move this turn of {speaker} to another speaker',
  moveTo: 'Move to {speaker}',

  // Voices to name on the home screen (SPK-11, SPK-12).
  voicesTitle: 'Voices to name',
  voicesWaiting: '{count} waiting',
  recordedWhen: '{date}, {time}',
  talkOf: '{time} of talk',
  nameForVoice: 'Name for {speaker} of {when}',
  openRecording: 'Open recording',
  dismiss: 'Dismiss',
  showMore: 'Show more',
  voiceNamed: '{speaker} is now {name}.',
  voiceNotThem: '{speaker} is not {name}.',
  voiceDismissed: '{speaker} dismissed.',

  // People on the home screen (SPK-8).
  peopleTitle: 'People',
  inNoRecording: 'In no recording',
  inOneRecording: 'In 1 recording',
  inRecordings: 'In {count} recordings',
  oneSavedVoice: '1 saved voice',
  savedVoices: '{count} saved voices',
  personActions: 'Actions for {name}',
  renameMenu: 'Rename…',
  deleteMenu: 'Delete…',
  renamePerson: 'New name for {name}',
  nameTaken: 'Another person already has that name.',
  deleteTitle: 'Delete {name}?',
  deleteBody: 'Every speaker named {name} becomes numbered again.',
  deleteOneVoice: 'Their saved voice is deleted too.',
  deleteVoices: 'Their {count} saved voices are deleted too.',
  deleteFinal: 'This can’t be undone.',
  deletePerson: 'Delete',
  personDeleted: '{name} deleted.',
  showAll: 'Show all {count}',
  showFewer: 'Show fewer',
};
