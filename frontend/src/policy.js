// Helpers for the Policy guidance screen; kept free of React so they can be unit tested.
const general = [
  'How can a resident check the status of an existing 311 request?',
  'The request is past its SLA. What can the resident do?',
];

const byCategory = {
  'Maintenance Complaint': 'How long does L&I take to respond to a maintenance complaint?',
  'Construction Complaints': 'How long does L&I take to respond to work without a permit?',
  'Dangerous Building Complaint': 'How quickly does L&I respond to a dangerous building complaint?',
  'Abandoned Vehicle': 'How long does it take to remove an abandoned vehicle?',
  'Illegal Dumping': 'How should illegal dumping be reported?',
  'Rubbish/Recyclable Material Collection': 'When should a missed trash pickup be reported?',
  'Sanitation Violation': 'What counts as a sanitation code violation?',
  'Street Defect': 'How quickly are potholes repaired?',
  'Street Paving': 'How quickly are potholes repaired?',
  'Street Light Outage': 'Who repairs broken street and alley lights?',
  'Alley Light Outage': 'Who repairs broken street and alley lights?',
  'Graffiti Removal': 'How long does graffiti removal take?',
  'Traffic Signal Emergency': 'How is a broken traffic light reported?',
  'Stop Sign Repair': 'How is a problem with a traffic sign reported?',
  'Dead Animal in Street': 'Will the City remove a dead animal from a sidewalk?',
  'Homeless Encampment Request': 'Where can someone get help with homelessness?',
  'Manhole Cover': 'Who should be contacted about a missing manhole cover?',
  'Line Striping': 'How can faded line striping be repainted?',
};

export function suggestedQuestions(category) {
  const specific = byCategory[category];
  return specific ? [specific, ...general] : general;
}

export function ticketQuestions(ticket) {
  if (!ticket?.id) return [];
  return [
    `Why does ${ticket.id} have this delay risk estimate and SHAP breakdown?`,
    `Summarize ${ticket.id}'s metadata, workload risk factors, and SHAP values.`,
  ];
}

// Split "text [1] more [2]" into text and citation-number parts for rendering links.
export function citationParts(answer = '') {
  return answer.split(/(\[\d+\])/).filter(Boolean).map((part) => {
    const match = /^\[(\d+)\]$/.exec(part);
    return match ? { cite: Number(match[1]) } : { text: part };
  });
}
