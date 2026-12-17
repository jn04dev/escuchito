// Las palabras de la función speakers en español (L19): la fila de hablantes del lector y las
// acciones de cada turno, Voces por nombrar y Personas en la pantalla de inicio.
export default {
  // La fila de una grabación sin hablantes: una sola línea clara (SPK-1, SPK-13, fila 8 de L11).
  failed: 'Hablantes no disponibles.',
  retry: 'Reintentar',
  notKept: 'Hablantes no disponibles: no se pudo guardar el audio de una parte.',
  pending: 'Distinguiendo a los hablantes…',
  tooShort: 'Hay muy poca voz para distinguir a los hablantes.',
  noAudio: 'Sin hablantes: el audio de esta grabación no se guardó.',
  expired: 'Sin hablantes: el audio caducó antes de identificar a los hablantes.',
  notYet: 'Los hablantes se identifican cuando se guarda el audio.',
  noneFound: 'No se encontraron hablantes en esta grabación.',

  // Los chips de una grabación con hablantes (UI-6, SPK-2).
  speakers: 'Hablantes',
  speaker: 'Hablante {number}',
  seconds: '{count} s',
  minutes: '{count} min',

  // El fragmento de un hablante (SPK-5).
  playClip: 'Escuchar el fragmento de {speaker}',
  stopClip: 'Detener el fragmento de {speaker}',
  noClip: 'Aún no hay fragmento de {speaker}',
  clipFailed: 'No se pudo reproducir el fragmento de {speaker}.',

  // Nombrar a un hablante (SPK-6, SPK-7).
  actionsFor: 'Acciones de {speaker}',
  nameSpeaker: 'Nombrar…',
  changeName: 'Cambiar el nombre…',
  nameFor: 'Nombre de {speaker}',
  namePlaceholder: 'Escribe un nombre',
  knownNames: 'Nombres conocidos',
  save: 'Guardar',
  cancel: 'Cancelar',
  nameEmpty: 'Escribe un nombre primero.',

  // Quitar un nombre, unir, y Deshacer (SPK-7).
  removeName: 'Quitar el nombre',
  sameAs: 'Es la misma persona que {speaker}',
  undo: 'Deshacer',
  undoName: 'Deshacer el nombre',
  undoUnname: 'Deshacer quitar el nombre',
  undoMerge: 'Deshacer la unión',
  undoMove: 'Deshacer el cambio de turno',
  undoDismiss: 'Deshacer el descarte',
  undoAnswer: 'Deshacer la respuesta',

  // Una sugerencia de nombre (SPK-10).
  soundsLike: 'Suena como {name}',
  yes: 'Sí',
  notThem: 'No es',

  // Un hablante identificado automáticamente (v1.3, Configuración: Identificar solas las voces que conozco bien).
  autoMatched: 'Identificado automáticamente',
  autoMatchedHint: 'Escuchito puso este nombre por sí solo porque la voz se parece mucho a la voz guardada de esta persona. Deshazlo si es otra persona.',
  autoUndo: 'Deshacer',
  autoKeep: 'Conservar',
  undoAutoUndo: 'Deshacer quitar la identificación',
  undoAutoKeep: 'Deshacer conservar la identificación',

  // Mover un turno (SPK-7).
  moveTurn: 'Pasar este turno de {speaker} a otro hablante',
  moveTo: 'Pasar a {speaker}',

  // Voces por nombrar en la pantalla de inicio (SPK-11, SPK-12).
  voicesTitle: 'Voces por nombrar',
  voicesWaiting: '{count} en espera',
  recordedWhen: '{date}, {time}',
  talkOf: '{time} de voz',
  nameForVoice: 'Nombre de {speaker} del {when}',
  openRecording: 'Abrir la grabación',
  dismiss: 'Descartar',
  showMore: 'Mostrar más',
  voiceNamed: '{speaker} ahora es {name}.',
  voiceNotThem: '{speaker} no es {name}.',
  voiceDismissed: '{speaker} descartado.',

  // Personas en la pantalla de inicio (SPK-8).
  peopleTitle: 'Personas',
  inNoRecording: 'En ninguna grabación',
  inOneRecording: 'En 1 grabación',
  inRecordings: 'En {count} grabaciones',
  oneSavedVoice: '1 voz guardada',
  savedVoices: '{count} voces guardadas',
  personActions: 'Acciones de {name}',
  renameMenu: 'Cambiar el nombre…',
  deleteMenu: 'Eliminar…',
  renamePerson: 'Nuevo nombre de {name}',
  nameTaken: 'Otra persona ya tiene ese nombre.',
  deleteTitle: '¿Eliminar a {name}?',
  deleteBody: 'Cada hablante con el nombre {name} vuelve a tener un número.',
  deleteOneVoice: 'También se elimina su voz guardada.',
  deleteVoices: 'También se eliminan sus {count} voces guardadas.',
  deleteFinal: 'No se puede deshacer.',
  deletePerson: 'Eliminar',
  personDeleted: 'Se eliminó a {name}.',
  showAll: 'Mostrar las {count}',
  showFewer: 'Mostrar menos',
};
