"""Certificates, consents and assessment forms the front desk can issue.

One entry per form: its wording, what can be typed in, and how it prints.
Anything left empty prints as a dotted line (or as the choices, "Male / Female")
to be completed by hand, so every field is optional.

Text tokens: ``{key}`` prints a field; ``{key:60}`` sets the dotted-line length
used when it is empty. Built-in tokens: patient, relation (S/o …), address,
doctor, He_She, he_she, his_her, him_her, hospital.

Body blocks (drawn by app/utils/certificate_pdf.py):
  ("p", text[, style])                    paragraph; style: bold, note, small
  ("p_when", key, {value: text}, default) paragraph chosen by a field's value
  ("h", text)                             heading
  ("list", [text, …][, numbered])         numbered points or bullets
  ("free", key, lines)                    typed paragraphs, or ruled lines
  ("text", label, key, lines, ruled)      label with typed text, or space to write
  ("pairs", [(label, key), (label, key)]) short label/value pairs in columns
  ("checks", label, key)                  tick boxes for a field's options
  ("yesno", text, key)                    question with YES / NO boxes
  ("grid", [(heading, key), …])           one-row table (vitals)
  ("rows", key, min_rows)                 table with one line per typed row
  ("form", [[cell, …], …], widths)        table; a cell is text or a "{key}" token
  ("sign", [(label, name_key), …], date)  signature columns with names below
  ("signline", label, name_key)           one signature on a line, with the date
  ("rule",)                               divider
"""
from __future__ import annotations

from typing import Any

GROUPS = (
    ("certificate", "Certificates"),
    ("consent", "Consent forms"),
    ("assessment", "Assessment forms and cards"),
)

RELATIONS = ("S/o", "D/o", "W/o", "H/o", "C/o")

# Lengths accepted from the form, per field type.
MAX_LENGTH = {"text": 300, "textarea": 4000}
MAX_ROWS = 30

YES_NO = ("Yes", "No")


def _f(key: str, label: str, type: str = "text", options=None, default=None, help=None, columns=None) -> dict:
    field: dict[str, Any] = {"key": key, "label": label, "type": type}
    if options:
        field["options"] = list(options)
    if default is not None:
        field["default"] = default
    if help:
        field["help"] = help
    if columns:
        field["columns"] = [{"key": k, "label": text} for k, text in columns]
    return field


_PLACE = _f("place", "Place")
_ATTENDANT = [
    _f("attendant_name", "Attendant's name"),
    _f("attendant_relation", "Attendant's relation to patient"),
]
_NURSE = _f("nurse_name", "Staff nurse's name")

_SIGN_3 = ("sign", [
    ("Patient's Signature", "patient"),
    ("Attendant's Signature", "attendant_name"),
    ("Doctor's Signature", "doctor"),
], True)
_SIGN_4 = ("sign", [
    ("Patient's Signature", "patient"),
    ("Attendant's Signature", "attendant_name"),
    ("Doctor's Signature", "doctor"),
    ("Staff Nurse's Signature", "nurse_name"),
], True)
_PLACE_DATE = ("pairs", [("Place", "place"), ("Date", "certificate_date")])


CERTIFICATES: list[dict[str, Any]] = [
    # ── Certificates ────────────────────────────────────────────────────
    {
        "key": "birth", "prefix": "BC", "group": "certificate", "title": "Birth Certificate",
        "note": "Choose the mother as the patient.",
        "fields": [
            _f("baby_sex", "Baby", "select", ("Male", "Female")),
            _f("birth_date", "Date of birth", "date"),
            _f("birth_time", "Time of birth", "time"),
            _f("birth_weight", "Weight at birth (kg)"),
            _f("delivery_mode", "Delivery", "select", ("NVD", "LSCS")),
            _PLACE,
        ],
        "body": [
            ("p", "This is to certify that {patient} {relation} R/o {address:50} delivered a {baby_sex} baby "
                  "in this hospital on {birth_date:24} at {birth_time:20}."),
            ("p", "At the time of birth the weight of the baby was {birth_weight:14} kg."),
            ("p", "The delivery of the baby was performed through {delivery_mode}."),
            ("p", "Delivery was conducted by {doctor:50}."),
            _PLACE_DATE,
            ("sign", [("Stamp & Sign of Doctor", "doctor")], False),
        ],
    },
    {
        "key": "death", "prefix": "DC", "group": "certificate", "title": "Death Certificate",
        "fields": [
            _f("death_at", "Date and time of death", "datetime"),
            _f("cause_a", "(a) Disease or condition directly leading to death", "textarea"),
            _f("cause_b", "(b) Due to (or as a consequence of)", "textarea"),
            _f("cause_c", "(c) Antecedent cause", "textarea"),
            _f("cause_d", "(d) Due to (or as a consequence of)", "textarea"),
            _f("other_conditions", "Other significant conditions", "textarea"),
            _f("interval", "Approximate interval between onset and death"),
            _PLACE,
        ],
        "body": [
            ("p", "<b>Date & time of death:</b> {death_at:50}"),
            ("h", "Cause of Death"),
            ("p", "I. Disease or condition directly leading to death"),
            ("p", "(a) {cause_a:110}"),
            ("p", "due to (or as a consequence of)"),
            ("p", "(b) {cause_b:110}"),
            ("p", "Antecedent causes: morbid condition, if any, giving rise to the above cause, "
                  "stating the underlying condition last"),
            ("p", "(c) {cause_c:110}"),
            ("p", "due to (or as a consequence of)"),
            ("p", "(d) {cause_d:110}"),
            ("text", "II. Other significant conditions contributing to the death, but not related to the disease "
                     "or condition causing it", "other_conditions", 2, True),
            ("p", "<b>The approximate interval between onset and death:</b> {interval:50}"),
            _PLACE_DATE,
            ("sign", [("Stamp & Sign of Doctor", "doctor")], False),
        ],
    },
    {
        "key": "medical", "prefix": "MC", "group": "certificate", "title": "Medical Certificate",
        "fields": [
            _f("diagnosis", "Suffering from", "textarea"),
            _f("rest_days", "Rest advised (days)"),
            _PLACE,
        ],
        "body": [
            ("p", "This is to certify that I have carefully examined {patient} {relation}."),
            ("p", "Based on my clinical examination, I have diagnosed that {he_she} is suffering from "
                  "{diagnosis:70}."),
            ("p", "{He_She} is advised to rest for {rest_days:14} days, which, considering the effect of the "
                  "disease, is necessary for the restoration of {his_her} health."),
            _PLACE_DATE,
            ("sign", [("Patient's Signature", "patient"), ("Stamp & Sign of Doctor", "doctor")], False),
        ],
    },
    {
        "key": "fitness", "prefix": "FC", "group": "certificate", "title": "Fitness Certificate",
        "fields": [
            _f("diagnosis", "Diagnosed with", "textarea"),
            _f("illness_date", "Date of illness", "date"),
            _f("rest_days", "Rest advised (days)"),
            _f("resume_date", "Fit to resume from", "date"),
            _f("purpose", "Purpose", default="duty / joining for employment"),
            _PLACE,
        ],
        "body": [
            ("p", "This is to certify that {patient} {relation} is / was diagnosed with {diagnosis:60} issues dated "
                  "{illness_date:24} that are likely to interfere with the effectiveness of {his_her} work."),
            ("p", "{patient} had been advised rest for {rest_days:14} days since found ill."),
            ("p", "{patient} has been examined by me and found fit to resume {his_her} normal duties / attendance "
                  "from {resume_date:24}. {He_She} is in good health and can perform to {his_her} full capacity "
                  "without any hindrance."),
            ("p", "This medical fitness certificate is provided to {him_her} for the purpose of {purpose:50}."),
            _PLACE_DATE,
            ("sign", [("Patient's Signature", "patient"), ("Stamp & Sign of Doctor", "doctor")], False),
        ],
    },
    {
        "key": "blood", "prefix": "BL", "group": "certificate", "title": "Blood Certificate",
        "note": "Request for blood or blood components.",
        "fields": [
            _f("previous_pregnancies", "Previous pregnancies", "yesno", YES_NO),
            _f("previous_transfusions", "Previous transfusions", "yesno", YES_NO),
            _f("previous_reactions", "Previous reactions", "yesno", YES_NO),
            _f("blood_group", "Blood group (if known)"),
            _f("transfusion_reason", "Reasons for transfusion", "textarea"),
            _f("request_type", "Request", "checks",
               ("Emergency", "Urgent", "Standard", "Group & Save", "Major Haemorrhage Protocol Instigated")),
            _f("units_prc", "Packed red cells (units)"),
            _f("units_ffp", "FFP (units)"),
            _f("units_platelets", "Platelets (units)"),
            _f("units_cryo", "Cryoprecipitate (units)"),
            _f("units_whole", "Whole blood (units)"),
            _f("required_date", "Date required", "date"),
            _f("required_time", "Time required", "time"),
            _f("doctor_mobile", "Doctor's mobile no."),
            _f("request_date", "Date of request", "date"),
            _f("request_time", "Time of request", "time"),
        ],
        "body": [
            ("h", "History"),
            ("yesno", "Previous pregnancies", "previous_pregnancies"),
            ("yesno", "Previous transfusions", "previous_transfusions"),
            ("yesno", "Previous reactions", "previous_reactions"),
            ("p", "<b>Blood group (if known):</b> {blood_group:30}"),
            ("text", "Reasons for transfusion", "transfusion_reason", 2, True),
            ("checks", "Request", "request_type"),
            ("form", [
                ["<b>Component</b>", "<b>Units</b>"],
                ["Packed Red Cells", "{units_prc:0}"],
                ["FFP", "{units_ffp:0}"],
                ["Platelets", "{units_platelets:0}"],
                ["Cryoprecipitate", "{units_cryo:0}"],
                ["Whole Blood", "{units_whole:0}"],
            ], (0.6, 0.4)),
            ("pairs", [("Date required", "required_date"), ("Time required", "required_time")]),
            ("pairs", [("Name of the doctor", "doctor"), ("Doctor mobile no.", "doctor_mobile")]),
            ("pairs", [("Date of request", "request_date"), ("Time of request", "request_time")]),
            ("sign", [("Signature", "doctor")], False),
        ],
    },
    {
        "key": "general", "prefix": "GC", "group": "certificate", "title": "Certificate",
        "name": "General Certificate",
        "note": "Type any wording. Left empty, it prints ruled lines.",
        "fields": [
            _f("heading", "Heading", default="Certificate"),
            _f("content", "Certificate text", "textarea"),
            _PLACE,
        ],
        "title_field": "heading",
        "body": [
            ("free", "content", 12),
            _PLACE_DATE,
            ("sign", [("Stamp & Sign of Doctor", "doctor")], False),
        ],
    },

    # ── Consent forms ───────────────────────────────────────────────────
    {
        "key": "consent_surgery", "prefix": "CSU", "group": "consent", "title": "Consent for Surgery",
        "fields": [
            _f("procedure", "Procedure / operation"),
            *_ATTENDANT,
            _f("witness_name", "Witness's name"),
        ],
        "body": [
            ("list", [
                "I / guardian of the patient {patient} hereby authorize {doctor:50} and / or such associates as may be "
                "designated by him / her to treat the condition which appears indicated.",
                "I consent to the procedure / operation {procedure:60}. I have had the opportunity to ask the doctor "
                "questions about the operation / procedure, all of which have been answered to my satisfaction.",
                "I have been made aware of certain risks, hazards, complications and consequences that are associated "
                "with the above operation and procedure(s), as well as possible alternative modes of treatment.",
                "I have also been informed that there are other risks, such as severe loss of blood, infection, cardiac "
                "arrest, increase of BP, stroke etc. I am aware that the practice of medicine and surgery is not an "
                "exact science and I acknowledge that no guarantee or assurance has been made to me concerning the "
                "results of the above operation, treatment or procedures.",
                "I also consent to the admittance of observers to the operation room and to the photographing or "
                "televising of the operation or procedure to be performed, including appropriate portions of my body, "
                "for the purpose of advancing medical education and for medical or scientific purposes, provided my "
                "identity is not revealed by either the pictures or the descriptive text accompanying them.",
                "I hereby release and absolve the above physician and / or his / her associates & assistants and the "
                "hospital from all responsibility and liability whatsoever for any condition or complication which may "
                "result from the said operative medical procedure.",
                "I realize that sometimes, because of the emergent nature of a postoperative medical complication, the "
                "above physician(s) may not be able to arrive in time. I understand that in that event efforts will be "
                "made to secure the services of another physician and I hereby authorize care and treatment as above "
                "by such other physician.",
                "I have been made fully aware that the drugs prescribed to me / my relative carry various degrees of "
                "long / short term complications. A physician is in no way responsible should such a complication "
                "occur.",
                "I shall be fully responsible for any consequences that may result from not following the rules, "
                "regulations and instructions of the hospital, which I have carefully understood.",
                "I declare that I have no valuables with me.",
                "I undertake to pay all the hospital bills.",
                "I understand that spectacles may be needed after cataract operation with intraocular lens "
                "implantation.",
            ], True),
            ("p", "<b>Attendant's relation to patient:</b> {attendant_relation:40}"),
            ("sign", [
                ("Patient's / Attendant's Signature (left hand thumb impression)", "attendant_or_patient"),
                ("Witness's Signature", "witness_name"),
                ("Doctor's Signature", "doctor"),
            ], True),
        ],
    },
    {
        "key": "consent_endoscopy", "prefix": "CEN", "group": "consent", "title": "Consent for Endoscopy",
        "fields": [
            _f("procedure", "Procedure"),
            _f("anaesthesia", "Under", "select", ("LA", "GA")),
            *_ATTENDANT,
        ],
        "body": [
            ("p", "I, {patient}, hereby consent, agree and authorize the performance upon myself of the following "
                  "procedure {procedure:70} under {anaesthesia} and any other additional procedure as deemed necessary "
                  "or advisable during the endoscopy. I understand the responsible doctor will be {doctor:50}."),
            ("p", "The nature and purpose of the procedure, expected results, alternative methods of treatment, risks "
                  "involved (like pancreatitis, bleeding, cholangitis and perforation) and / or death, have been "
                  "explained to me in the language I understand and no assurance has been given as to the results that "
                  "may be obtained. I understand that in addition to the above more common complications, sometimes "
                  "rare complications or accidental failures / breakage of instrument may occur for which I will not "
                  "hold the doctor or the institute staff responsible."),
            ("p", "I have had an opportunity to ask all questions regarding my illness / treatment and the same have "
                  "been satisfactorily answered by the attending doctor. I consent to the administration of any such "
                  "medications as may be considered necessary or advisable to provide sedation or anaesthesia. I have "
                  "also been explained the advantages and risks involved in sedation and anaesthesia."),
            ("p", "I have informed the doctor about all my previous illnesses, allergies, present medications, drug "
                  "reactions, surgical procedures and all other facts relevant to my treatment. I also hereby state "
                  "that I am adequately fasting for the procedure. I will not hold the institute or the doctors "
                  "responsible for any of the consequences which may arise from non-compliance or non-disclosure of "
                  "the same."),
            ("p", "I further consent and agree to the publication of my treatment for medical, scientific or "
                  "educational purposes provided the pictures or the descriptive texts accompanying them do not reveal "
                  "my identity."),
            ("p", "I hereby release the hospital, its personnel, attending doctors, anaesthetists, pathologist, "
                  "radiologist and all other persons participating in my care from any liability whatsoever for any "
                  "untoward, accidental or unfavourable consequences or result that may arise out of or in the course "
                  "of my treatment (including surgery and anaesthesia) at this centre."),
            ("p", "The above has been explained to me in the language that I understand and after having fully "
                  "understood the same, I am signing this consent cum undertaking of my own free will and in a fully "
                  "alert state of mind."),
            _SIGN_3,
        ],
    },
    {
        "key": "consent_sedation", "prefix": "CSE", "group": "consent", "title": "Consent for Sedation",
        "fields": [*_ATTENDANT, _NURSE],
        "body": [
            ("p", "I / We hereby give my consent for {patient} to be administered drugs for sedation as and when "
                  "necessary for me / my relative. All the drawbacks of the treatment have been explained to us by "
                  "the administration."),
            _SIGN_4,
        ],
    },
    {
        "key": "consent_transfusion", "prefix": "CBT", "group": "consent", "title": "Blood Transfusion Consent",
        "fields": [*_ATTENDANT, _NURSE],
        "body": [
            ("p", "For the treatment of my patient, {patient}, {doctor:50} has advised me that I / the patient need or "
                  "may need blood / blood components for medical / surgical treatment for myself / the patient. It is "
                  "also explained to me, in the language I / the patient understand well, that the chances for "
                  "improvement or recovery may be helped by transfusion of blood / blood components such as packed red "
                  "blood cells, fresh frozen plasma, platelets or cryoprecipitate."),
            ("p", "The doctor has explained the benefits that are expected from my / the patient being transfused as "
                  "well as the risks. I understand that all blood bank units are screened for HIV I & II, HBsAg, "
                  "Anti-HCV, VDRL and MP using the standard available techniques and reagents. No known test method "
                  "can offer 100% assurance that these products will not transmit diseases."),
            ("p", "I also understand that there is still a very small chance (one in a thousand) that the blood "
                  "components will be incompatible with my / the patient's body and a transfusion reaction (haemolytic "
                  "transfusion reaction) can occur, which can be treated successfully but on very rare occasions can "
                  "turn fatal."),
            ("p", "There is a small chance that the blood components may contain a virus that will enter my system and "
                  "may not be recognized as an infection for many months or years. Even with proper testing, my chance "
                  "of contracting viral hepatitis or HIV is remotely possible."),
            ("p", "I also understand that allergic reactions to blood / its components such as hives, itching and "
                  "fever are more common but can be treated, and may not even require the transfusion to be stopped."),
            ("p", "I have had an opportunity to ask questions regarding blood transfusions and all my queries are "
                  "answered to my full satisfaction."),
            ("p", "I hereby give my consent for administering blood / components to myself / my relative.", "bold"),
            _SIGN_4,
        ],
    },
    {
        "key": "consent_thrombolysis_mi", "prefix": "CTM", "group": "consent",
        "title": "Consent for Thrombolysis in Acute M.I. & DIL Consent", "size": 9.5,
        "fields": [
            *_ATTENDANT,
            _f("vessels", "Vessels blocked", "select", ("one", "two", "three")),
            _f("symptoms", "Symptoms", "checks",
               ("chest pain", "breathlessness", "sweating", "fainting", "cough", "backache")),
            _f("drug", "Drug", "select", ("STREPTOKINASE", "TENECTEPLASE", "RETEPLASE")),
            _f("cath_lab", "Cardiac cath lab at this hospital", "select", ("Not available", "Available"),
               default="Not available"),
            _f("cost_streptokinase", "Streptokinase cost (INR)", default="2500 to 3000"),
            _f("cost_other", "Reteplase / Tenecteplase cost (INR)"),
        ],
        "body": [
            ("p", "I, {attendant_name:50} ({attendant_relation:20}) of the above mentioned patient, have admitted "
                  "him / her under the care of {doctor:50}. The doctor, after examining the patient thoroughly / going "
                  "through previous medical records and after preliminary investigation reports, has informed me that "
                  "the aforesaid patient is suffering from <b>HEART ATTACK</b> and his / her condition is very "
                  "<b>CRITICAL</b>."),
            ("p", "I was informed that out of the three major vessels that supply the heart, {vessels} may be totally "
                  "blocked by blood clots at present. Because of this the aforesaid patient has {symptoms}. He / she "
                  "needs the blocked vessel to be opened up immediately to save the heart muscles which are dying due "
                  "to lack of blood supply. It is also explained to me by the doctor that PTCA is the best method to "
                  "open up blocked vessels of the heart. Or else, the drug {drug} has to be given immediately, to "
                  "dissolve the clots, without wasting time. This drug is effective in about 60% of patients in "
                  "opening the blocked vessels. If the drug fails to open up a blocked vessel, then the patient will "
                  "need PTCA as a rescue measure urgently."),
            ("p_when", "cath_lab", {
                "Not available": "I am fully aware that this hospital does not have a cardiac cath lab facility to "
                                 "perform PTCA, but have still decided to stay here and request the doctor to "
                                 "administer {drug} as the first line of treatment for the patient now.",
                "Available": "I request the doctor to administer {drug} as the first line of treatment for the "
                             "patient now.",
            }, "Not available"),
            ("p", "The doctor also told me that 4 out of 100 patients receiving the drug treatment for heart attack may "
                  "bleed anywhere inside the body - brain, stomach ulcer, urinary tract etc. Sometimes blood "
                  "transfusion may be necessary. A brain bleed may even cause death of the patient or, if he / she "
                  "survives, one or more body parts may be paralysed for life. Having known all the side effects of "
                  "the drug treatment and the grave nature of the disease, I request the doctor to administer the drug "
                  "to the patient."),
            ("p", "The doctor has informed me about the cost of Inj. Streptokinase (INR {cost_streptokinase:24}) and "
                  "Reteplase / Tenecteplase (about INR {cost_other:30}) and I request the doctor to administer "
                  "{drug}. He / she also told me that the costly drug (Reteplase / Tenecteplase) causes lesser side "
                  "effects like bleeding, can be quickly administered and is more effective than Streptokinase."),
            ("p", "I also understand that the condition of the patient and urgency of the situation preclude him / her "
                  "from giving valid informed consent and the ability to make the choice between the two modalities of "
                  "treatment. So I stand on his / her behalf and give this consent to the doctor."),
            ("p", "I am also informed and fully aware that the heart function of the patient may worsen or stop any "
                  "time and there is no guarantee that the patient will become better or be cured, and the patient may "
                  "not survive despite the best efforts of the doctor and the team. I, of my own free will and in full "
                  "senses, without any compulsion, give full consent and admit / continue further treatment in this "
                  "hospital."),
            ("p", "I reiterate that the doctor and the team cannot be held responsible for any untoward outcome of the "
                  "patient at any time, despite the efforts to save the aforesaid patient. I also assure them of the "
                  "payment of fees and other charges, as requested by the hospital, from time to time."),
            _SIGN_3,
        ],
    },
    {
        "key": "consent_thrombolysis_stroke", "prefix": "CTS", "group": "consent",
        "title": "Consent for Thrombolysis in Stroke & DIL", "size": 9.5,
        "fields": [
            *_ATTENDANT,
            _f("symptoms", "Symptoms", "checks", ("LIMB WEAKNESS", "APHASIA", "CRANIAL NERVE PALSY")),
            _f("drug", "Drug", "select", ("ALTEPLASE", "TENECTEPLASE", "RETEPLASE")),
            _f("cost_drug", "Drug cost (INR)"),
        ],
        "body": [
            ("p", "I, {attendant_name:50} ({attendant_relation:20}) of the above mentioned patient, have admitted "
                  "him / her under the care of {doctor:50}. The doctor, after examining the patient thoroughly / going "
                  "through previous medical records and after preliminary investigation reports, has informed me that "
                  "the aforesaid patient is suffering from <b>BRAIN ATTACK [STROKE]</b> and his / her condition is "
                  "very <b>CRITICAL</b>."),
            ("p", "I was informed that of the major vessels that supply the brain, one / two / more may be totally "
                  "blocked by blood clots at present. Because of this the aforesaid patient has {symptoms}. He / she "
                  "needs the blocked vessel to be opened up immediately to save the brain tissues which are dying due "
                  "to lack of blood supply. It is also explained to me by the doctor that the drug {drug} has to be "
                  "given immediately, to dissolve the clots, without wasting time. This drug is effective in about 60% "
                  "of patients in opening the blocked vessels."),
            ("p", "I have still decided to stay here and request the doctor to administer {drug} as the first line of "
                  "treatment for the patient now. The doctor also told me that 4 out of 100 patients receiving the "
                  "drug treatment for brain attack may bleed anywhere inside the body - brain, stomach ulcer, urinary "
                  "tract etc. Sometimes blood transfusion may be necessary. A brain bleed may even cause death of the "
                  "patient or, if he / she survives, one or more body parts may be paralysed for life."),
            ("p", "Having known all the side effects of the drug treatment and the grave nature of the disease, I "
                  "request the doctor to administer the drug to the patient. The doctor has informed me about the cost "
                  "of the injection (about INR {cost_drug:30}) and I request the doctor to administer {drug}."),
            ("p", "I also understand that the condition of the patient and urgency of the situation preclude him / her "
                  "from giving valid informed consent and the ability to make the choice of treatment. So I stand on "
                  "his / her behalf and give this consent to the doctor."),
            ("p", "I am also informed and fully aware that the brain function of the patient may worsen or stop any "
                  "time and there is no guarantee that the patient will become better or be cured, and the patient may "
                  "not survive despite the best efforts of the doctor and the team."),
            ("p", "I, of my own free will and in full senses, without any compulsion, give full consent and admit / "
                  "continue further treatment in this hospital. I reiterate that the doctor and the team cannot be "
                  "held responsible for any untoward outcome of the patient at any time, despite the efforts to save "
                  "the aforesaid patient. I also assure them of the payment of fees and other charges, as requested by "
                  "the hospital, from time to time."),
            _SIGN_3,
        ],
    },
    {
        "key": "consent_restraint", "prefix": "CRE", "group": "consent", "title": "Restraint Consent", "size": 9.5,
        "fields": [
            *_ATTENDANT,
            _f("situation", "a. Emergency situation that resulted in the restraint", "textarea"),
            _f("alternatives", "b. Alternatives or less restrictive interventions attempted", "textarea"),
            _f("initiated_by", "c. Name and title of staff member initiating restraint"),
            _f("restraint_times", "d. Date / time of initiation and release"),
            _f("response", "e. Patient's response and rationale for continued use", "textarea"),
            _f("informed", "f. Patient informed of behaviour and criteria for release", "textarea"),
        ],
        "body": [
            ("p", "I, {patient}, do hereby give my full voluntary and free consent to the performance of physical or "
                  "chemical restraint. Restraint of any kind is used only when the patient's behaviour presents a "
                  "danger to himself or herself or another person. {doctor:50} has explained to me the consequences. I "
                  "have read and understood the information (printed below) and the same has also been conveyed to me "
                  "in my own language and I have cleared all my doubts. I have declared my history of any drug "
                  "allergy, history of past illnesses and personal history including my habits and addiction at the "
                  "time of admission and the same cannot be changed unless supported by proofs."),
            ("p", "NOTE - Restraint use in mentally ill patients is regulated by the Mental Healthcare Act 2017 in "
                  "India. At times, persons with mental disorders become dangerous to self, others or towards "
                  "property, warranting an emergency intervention in the form of restraint. Restraint, as a matter of "
                  "policy, should be implemented after attempting alternatives, only under extreme circumstances as a "
                  "last resort and not as a punishment. It should be an intervention focused at managing the concerned "
                  "behaviour for a given point of time. Restraint should always result in safety and should ensure "
                  "that the human rights of mental health care users are upheld.", "note"),
            ("p", "For each use of restraint, the following information shall be documented in the patient's medical "
                  "record:", "bold"),
            ("text", "a. The emergency situation that resulted in the restraint event", "situation", 1, True),
            ("text", "b. Alternatives or other less restrictive interventions attempted, or the clinical determination "
                     "that less restrictive techniques could not be safely applied", "alternatives", 1, True),
            ("text", "c. The name and title of the staff member initiating restraint", "initiated_by", 1, True),
            ("text", "d. The date / time of initiation and release", "restraint_times", 1, True),
            ("text", "e. The patient's response to restraint, including the rationale for continued use of the "
                     "intervention", "response", 1, True),
            ("text", "f. That the patient was informed of the behaviour that resulted in restraint and the criteria "
                     "necessary for release", "informed", 1, True),
            ("h", "Frequently asked questions about restraint"),
            ("p", "What is a physical restraint?", "bold"),
            ("list", ["A physical restraint is something that limits or stops a person from moving. For example: "
                      "mittens, soft wrist restraint or abdominal belt."]),
            ("p", "When is physical restraint used?", "bold"),
            ("list", [
                "A physical restraint is used when a patient's safety is at risk. For instance: a patient at risk of "
                "falling; hurting themselves or others; pulling out tubes; or acting in an aggressive or violent way.",
                "A physical restraint is always a last resort, when alternative measures (for example, a bed alarm, a "
                "specific chair with an angled seat or a sleeve to hide an intravenous line in an arm) and other "
                "treatments put in place by the health care team have not worked.",
            ]),
            ("p", "What happens when a physical restraint is needed?", "bold"),
            ("list", [
                "The health care team will explain why your relative needs physical restraint and will ask you for "
                "verbal consent. This means that you understand why physical restraint is needed and that you approve. "
                "A family member can refuse physical restraint use if there is no immediate danger to the patient or "
                "other people around them.",
                "A strong health assessment of your relative will be done by the health care team so they can identify "
                "possible factors that may trigger behaviours that put your relative at risk.",
                "While a patient has physical restraint, he / she is watched very closely by the health care team. The "
                "restraint is removed as soon as possible.",
            ]),
            ("p", "What type of physical restraint does my relative need?", "bold"),
            ("list", [
                "There are many types of physical restraints.",
                "The type of physical restraint your relative needs depends on their safety risk, such as risk of "
                "pulling out tubes, risk of falling or risk of self harm.",
                "The health care team uses the least restraining option if a restraint is needed.",
            ]),
            ("p", "What are the possible benefits when using physical restraint?", "bold"),
            ("list", [
                "Can decrease the risk of falling or hurting themselves or others.",
                "Can prevent the patient from hurting themselves if they attempt to remove medical treatment such as "
                "a catheter.",
            ]),
            ("p", "What are the risks of using restraints?", "bold"),
            ("list", [
                "<b>Elimination problems:</b> You may become constipated (unable to have a BM) because you could not "
                "drink enough liquids or move around enough. Or, you can become incontinent, which means losing bowel "
                "and bladder control if you are in restraints. This may happen because the restraints did not allow "
                "you to get up to use the toilet when needed. Always call your caregiver if you have to go to the "
                "bathroom.",
                "<b>Injury problems:</b> Severe injuries have been caused by restraints when they are not used "
                "correctly. You could get caught in the restraint, choke and die if the restraint is put on wrong. You "
                "may become more upset or out of control than before the restraints were used. You may also fight "
                "against the restraints. Fighting to get out of the restraints can cause very bad falls and injuries. "
                "Always call your caregiver if you need help or if you are afraid.",
                "<b>Lung problems:</b> You may be more likely to get pneumonia (lung infection). This is caused by not "
                "moving around enough and not breathing deeply. Swallowing your secretions (spit) into your lungs or "
                "choking on food or liquids can also cause lung problems.",
                "<b>Mental problems:</b> Restraints may cause you to feel you are being punished. You may be afraid "
                "that you will not be able to get help in an emergency. You can become depressed. Restraints can bring "
                "back bad feelings of being abused if you have been abused in the past. Being restrained can also be "
                "embarrassing. You may become more confused and need more help to do things you used to do on your "
                "own.",
                "<b>Nutritional problems:</b> You may not feel like eating or drinking as much if you are in "
                "restraints. You may need someone to help you eat or drink. You may become weak and low on body fluids "
                "if you do not eat or drink enough.",
                "<b>Physical problems:</b> Bone strength may decrease because of less activity if you are in a "
                "restraint for a long time. This can lead to bone fractures. Muscles can contract (tighten) and shrink "
                "if you cannot move freely. This can make you weak and have pain when you move. Skin can break down "
                "and cause sores if you do not move enough. These sores may happen under the restraints and on other "
                "parts of the body. Blood flow can decrease to the area under the restraints if they are too tight. "
                "This can cause long-term damage to muscles and nerves if blood flow is cut off by the restraint. "
                "Blood clots can form and cause blood flow problems to important body parts, like your lungs or "
                "brain.",
            ]),
            ("p", "What are the safety issues when using restraints?", "bold"),
            ("p", "Restraints can be very dangerous if not used correctly. So, caregivers will try other ways to make "
                  "sure you are safe before using restraints. Talk to your caregivers if you have questions about your "
                  "care and the need for restraints. The following safety things will be done if you need restraints:"),
            ("list", [
                "<b>Doctor's order:</b> Your doctor must order restraints. The written order will tell the caregivers "
                "what type of restraint to use. The order also says how long they will be used and when they can be "
                "removed. Restraints should only be used for a short time. And, restraints are used only after other "
                "things have been tried to keep you safe.",
                "<b>Family:</b> Your family will be called around the time you are put into restraints. This is done "
                "only if you and your family had both agreed to have your family called.",
                "<b>Safety checks:</b> Caregivers are specially trained in how to care for patients in restraints. "
                "Caregivers will check on you often to make sure you are safe and all your needs are met.",
            ]),
            ("p", "Guiding principles for the use of restraints", "bold"),
            ("list", [
                "The safety and dignity of the patient must be ensured.",
                "The safety and well being of staff is also a priority.",
                "Prevention of violence is key.",
                "De-escalation should always be tried before the use of restraint.",
                "Restraint is used for the minimum period.",
                "All actions undertaken by staff are appropriate and proportional to the patient's behaviour.",
                "Any restraint used must be the least restrictive, to ensure safety.",
                "The patient must be closely monitored, so that any deterioration in their physical condition is noted "
                "and managed promptly and appropriately. Mechanical restraint requires 1:1 observation.",
                "Only appropriately trained staff should undertake restrictive interventions, to ensure the safety of "
                "patients and staff.",
            ], True),
            _SIGN_3,
        ],
    },
    {
        "key": "consent_dnr", "prefix": "DNR", "group": "consent", "title": "Do Not Resuscitate (DNR) Consent",
        "size": 9.5,
        "fields": [
            _f("guardian_signatory", "Guardian's name", help="Leave empty if the patient signs."),
            _f("witness_1", "First witness's name"),
            _f("witness_2", "Second witness's name"),
        ],
        "body": [
            ("p", "By way of a discussion with my health care physician, {doctor:50}, and after thorough consideration "
                  "of the implications of this Agreement, I, {declarant:50}, hereby request and make it known that in "
                  "the event my heart or my breathing should cease, no person nor medical procedure shall be initiated "
                  "or attempted to restart or resuscitate breathing or heart function."),
            ("p", "This order shall remain in effect unless otherwise revoked solely by my written request."),
            ("p", "I understand that this decision shall not prevent me from receiving other emergency medical care by "
                  "pre-hospital emergency medical care personnel and / or medical care directed by a physician."),
            ("p", "I give permission for this information to be given to the hospital emergency care personnel, "
                  "doctors, nurses, or other health personnel as deemed necessary to implement this directive."),
            ("p", "Being of sound mind, I voluntarily execute this order with full and complete understanding. "
                  "Therefore, I hereby agree to the \"Do Not Resuscitate\" (DNR) order."),
            ("signline", "Patient's / Guardian's Name & Signature", "declarant"),
            ("rule",),
            ("h", "Physician Acknowledgement"),
            ("p", "I affirm that this Declarant / Guardian is making an informed decision and that this directive is "
                  "the expressed wish of the Declarant / Guardian. A copy of this form is in the Declarant's permanent "
                  "medical record. In the event of cardiac or respiratory arrest, no chest compressions, assisted "
                  "ventilation, intubation, defibrillation, or cardiotonic medications are to be initiated."),
            ("signline", "Physician's Name & Signature", "doctor"),
            ("rule",),
            ("h", "Attestation of Witnesses"),
            ("p", "The Declarant executing this order appears to be of sound mind and under no duress, fraud, or undue "
                  "influence. I attest that I am of the age of consent (18 years or older) and that I have witnessed "
                  "the giving of consent by the above Declarant."),
            ("signline", "First Witness's Name & Signature", "witness_1"),
            ("signline", "Second Witness's Name & Signature", "witness_2"),
        ],
    },
    {
        "key": "consent_refusal", "prefix": "CRA", "group": "consent", "title": "Consent for Refusal of Admission",
        "fields": [_f("treatment", "Treatment advised", "textarea"), *_ATTENDANT],
        "body": [
            ("p", "I, {patient}, under the care of {doctor:50}, have been advised by the doctor that the treatment "
                  "{treatment:110} should be given to me."),
            ("p", "The doctor has fully explained to me the nature, purpose, risks, and benefits of the proposed "
                  "treatment, the possible alternatives thereto, and the risks and consequences of not proceeding. I "
                  "have been given an opportunity to ask questions, and all of my questions have been answered fully "
                  "and satisfactorily."),
            ("p", "I nonetheless refuse to consent to the proposed treatment. I am refusing the IPD admission for the "
                  "explained treatment / procedure.", "bold"),
            ("p", "I hereby release the hospital administration from any liability for ill effects that may result from "
                  "my decision to refuse to consent to the proposed treatment."),
            ("p", "I confirm that I have fully understood the treatment / procedure and the consequences of its "
                  "refusal."),
            _SIGN_3,
        ],
    },
    {
        "key": "consent_covid", "prefix": "COV", "group": "consent",
        "title": "Self-Declaration & Special COVID-19 Consent",
        "fields": [
            _f("covid_1", "Fever / cough / tiredness / difficulty in breathing?", "yesno", YES_NO),
            _f("covid_2", "Travelled outside India or came from another country?", "yesno", YES_NO),
            _f("covid_3", "Travelled anywhere in India in the last 60 days?", "yesno", YES_NO),
            _f("covid_4", "Personal or family history of COVID-19 or quarantine?", "yesno", YES_NO),
            _f("covid_5", "Known case among neighbours / apartment / society?", "yesno", YES_NO),
            _f("covid_6", "Diabetes / hypertension / lung disease?", "yesno", YES_NO),
            _f("covid_7", "Healthcare worker, or lived with COVID-19 patients?", "yesno", YES_NO),
            _f("witness_name", "Witness's name"),
            _f("witness_mobile", "Witness's mobile no."),
        ],
        "body": [
            ("p", "I, {patient} {relation}, hereby declare that:"),
            ("p", "During the lockdown period and with the current situation of the pandemic of COVID-19, I came to "
                  "this hospital by myself for routine / emergency treatment, e.g. consulting, admission, surgical "
                  "treatment or anaesthesia. If I am an asymptomatic carrier or undiagnosed patient of COVID-19, it is "
                  "my responsibility to take appropriate precautions and follow the protocols advised by my doctors. I "
                  "may be referred for further advance of the same disease to a designated nearby COVID-19 centre."),
            ("p", "I also know that I may get infection from the hospital or from doctors, and I will take every "
                  "precaution to prevent this from happening. I will never hold doctors or hospital staff accountable "
                  "if such occurs to me or to those accompanying me."),
            ("p", "I am filling the below questionnaire to the best of my knowledge:", "bold"),
            ("yesno", "1. Do you have fever / cough / tiredness / difficulty in breathing?", "covid_1"),
            ("yesno", "2. Have you travelled outside India and come back, or come from another country, during the "
                      "pandemic of COVID-19?", "covid_2"),
            ("yesno", "3. Have you travelled anywhere in India in the last 60 days?", "covid_3"),
            ("yesno", "4. Any personal or family history of positive COVID-19 or quarantine?", "covid_4"),
            ("yesno", "5. Any history of a known case of positive COVID-19 or quarantine patient in your neighbours / "
                      "apartment / society?", "covid_5"),
            ("yesno", "6. Are you suffering from any of the following diseases: diabetes / hypertension / lung "
                      "disease?", "covid_6"),
            ("yesno", "7. Are you a healthcare worker or have you interacted / lived with positive COVID-19 patients?",
             "covid_7"),
            ("sign", [
                ("Patient's Signature / Thumb Impression", "patient"),
                ("Witness's Signature / Thumb Impression", "witness"),
            ], True),
        ],
    },

    # ── Assessment forms and cards ──────────────────────────────────────
    {
        "key": "emergency_quick", "prefix": "EA", "group": "assessment", "title": "Emergency Assessment",
        "name": "Emergency Assessment (one page)",
        "fields": [
            _f("arrived_at", "Date and time", "datetime"),
            _f("brought_by", "Brought by"),
            _f("v_at", "Vitals taken at", "datetime"),
            _f("v_hr", "H/R (beats/min)"), _f("v_bp", "B.P. (mm Hg)"), _f("v_spo2", "SpO2 (%)"),
            _f("v_temp", "Temp (°F)"), _f("v_rr", "Resp. rate (breaths/min)"),
            _f("category", "Category of treatment", "checks", ("Emergency", "Urgent", "Non Urgent", "Brought Dead")),
            _f("physical", "Physical assessment", "checks", ("Conscious", "Unconscious", "Hyper", "Aggressive")),
            _f("arrival", "Arrival to hospital", "checks", ("On Foot", "On Wheel Chair", "On Stretcher", "Other")),
            _f("complaints", "Chief complaints", "textarea"),
            _f("diagnosis", "Provisional diagnosis", "textarea"),
            _f("medical_history", "Past medical history", "textarea"),
            _f("surgical_history", "Past surgical history", "textarea"),
            _f("investigations", "Investigation(s) done", "textarea"),
            _f("medicines", "Management of medication", "rows", columns=(
                ("medicine", "Medicine"), ("dosage", "Dosage"), ("duration", "Duration"),
                ("instruction", "Instruction"))),
            _f("instructions", "Instructions to patient", "textarea"),
        ],
        "body": [
            ("pairs", [("Date & time", "arrived_at"), ("Brought by", "brought_by")]),
            ("h", "Vitals Assessment"),
            ("grid", [("Date / Time", "v_at"), ("H/R", "v_hr"), ("B.P.", "v_bp"), ("SpO2", "v_spo2"),
                      ("Temp (°F)", "v_temp"), ("Resp. Rate", "v_rr")]),
            ("checks", "Category of treatment", "category"),
            ("checks", "Physical assessment", "physical"),
            ("checks", "Arrival to hospital", "arrival"),
            ("text", "Chief complaints", "complaints", 1, True),
            ("text", "Provisional diagnosis", "diagnosis", 1, True),
            ("text", "Past medical history", "medical_history", 1, True),
            ("text", "Past surgical history", "surgical_history", 1, True),
            ("text", "Investigation(s) done", "investigations", 1, True),
            ("h", "Management of Medication"),
            ("rows", "medicines", 4),
            ("text", "Instructions to patient", "instructions", 1, True),
            ("sign", [("Name & Sign of EMO / Consultant", "doctor")], True),
        ],
    },
    {
        "key": "emergency_detailed", "prefix": "ED", "group": "assessment", "title": "Emergency Assessment",
        "name": "Emergency Assessment (detailed)",
        "fields": [
            _f("arrived_at", "Date and time of arrival", "datetime"),
            _f("triage", "Triage category"),
            _f("mlc_no", "MLC no."),
            _f("arrival", "Mode of arrival", "checks", ("Walking", "Sitting", "Lying Down")),
            _f("complaints", "Presenting complaints", "textarea"),
            _f("history", "Any other relevant history", "textarea"),
            _f("v_bp", "B.P. (mm Hg)"), _f("v_hr", "Pulse (beats/min)"), _f("v_spo2", "SpO2 (%)"),
            _f("v_rr", "RR (breaths/min)"), _f("v_rbs", "RBS (mg/dl)"), _f("v_pain", "Pain score (0-10)"),
            _f("v_temp", "Temp (°F)"), _f("v_gcs", "G.C.S. (E, M, V)"),
            _f("general_exam", "General physical examination", "textarea"),
            _f("cns_consciousness", "CNS: level of consciousness"), _f("cns_pupils", "CNS: pupils"),
            _f("cns_plantars", "CNS: plantars"), _f("cns_motor", "CNS: sensory / motor"),
            _f("rs_air", "Respiratory: air entry"), _f("rs_sounds", "Respiratory: additional sounds"),
            _f("cvs_heart", "Cardiovascular: heart sound"), _f("cvs_murmurs", "Cardiovascular: murmurs"),
            _f("abd_palpation", "Abdomen: palpation"), _f("abd_organomegaly", "Abdomen: organomegaly"),
            _f("abd_bowel", "Abdomen: bowel sounds"),
            _f("local_exam", "Local examination", "textarea"),
            _f("plan", "Assessment, impression and plan", "textarea"),
            _f("management", "Management", "textarea"),
            _f("investigations", "Investigations", "textarea"),
            _f("outcome", "Outcome of emergency management", "checks",
               ("Patient Admitted", "Discharged with Follow-up Advice", "LAMA")),
            _f("followup_under", "Follow-up treatment under"),
            _f("followup_on", "Follow-up on / after", "date"),
        ],
        "body": [
            ("pairs", [("Date & time of arrival", "arrived_at"), ("Triage category", "triage")]),
            ("pairs", [("MLC no.", "mlc_no")]),
            ("checks", "Mode of arrival", "arrival"),
            ("text", "Presenting complaints", "complaints", 4, False),
            ("text", "Any other relevant history", "history", 3, False),
            ("grid", [("B.P.<br/>(mm Hg)", "v_bp"), ("Pulse<br/>(beats/min)", "v_hr"), ("SpO2<br/>(%)", "v_spo2"),
                      ("RR<br/>(/min)", "v_rr"), ("RBS<br/>(mg/dl)", "v_rbs"), ("Pain Score<br/>(0-10)", "v_pain"),
                      ("Temp<br/>(°F)", "v_temp"), ("G.C.S.<br/>(E,M,V)", "v_gcs")]),
            ("text", "General physical examination", "general_exam", 4, False),
            ("h", "Systemic Examination"),
            ("form", [
                ["<b>CNS</b>", "Level of consciousness", "Pupils", "Plantars", "Sensory / Motor"],
                ["", "{cns_consciousness:0}", "{cns_pupils:0}", "{cns_plantars:0}", "{cns_motor:0}"],
            ], (0.18, 0.25, 0.18, 0.18, 0.21)),
            ("form", [
                ["<b>Respiratory</b>", "Air entry", "Additional sounds (crepts / rhonchi)"],
                ["", "{rs_air:0}", "{rs_sounds:0}"],
                ["<b>Cardiovascular</b>", "Heart sound", "Additional sounds (murmurs)"],
                ["", "{cvs_heart:0}", "{cvs_murmurs:0}"],
            ], (0.18, 0.43, 0.39)),
            ("form", [
                ["<b>P/Abdomen</b>", "Palpation", "Organomegaly", "Bowel sounds"],
                ["", "{abd_palpation:0}", "{abd_organomegaly:0}", "{abd_bowel:0}"],
            ], (0.18, 0.28, 0.27, 0.27)),
            ("text", "Local examination", "local_exam", 2, True),
            ("text", "Assessment, impression & plan", "plan", 6, False),
            ("text", "Management", "management", 6, False),
            ("text", "Investigations", "investigations", 6, False),
            ("checks", "Outcome of emergency management", "outcome"),
            ("p", "To report for follow-up treatment under {followup_under:50} on / after {followup_on:30}"),
            ("sign", [("Doctor's Signature", "doctor")], True),
        ],
    },
    {
        "key": "day_care", "prefix": "DCC", "group": "assessment", "title": "Day Care Card",
        "fields": [
            _f("admitted_at", "Date and time of admission", "datetime"),
            _f("discharged_at", "Date and time of discharge", "datetime"),
            _f("history", "History", "textarea"),
            _f("vitals", "Vitals", "textarea"),
            _f("diagnosis", "Diagnosis", "textarea"),
            _f("medicines", "Medicines and fluids", "rows", columns=(
                ("date", "Date"), ("medicine", "Medicine"), ("time", "Time"), ("fluid", "Fluid"))),
        ],
        "body": [
            ("pairs", [("Date & time of admission", "admitted_at"), ("Date & time of discharge", "discharged_at")]),
            ("text", "History", "history", 6, True),
            ("text", "Vitals", "vitals", 2, True),
            ("text", "Diagnosis", "diagnosis", 2, True),
            ("rows", "medicines", 8),
            ("sign", [("Signature", "doctor")], False),
        ],
    },
]

BY_KEY = {c["key"]: c for c in CERTIFICATES}


def display_name(cert: dict) -> str:
    """Name shown on screen (two forms share the printed title)."""
    return cert.get("name") or cert["title"]


def public_catalog() -> list[dict]:
    """What the issue form needs: no print layout."""
    return [
        {
            "key": c["key"],
            "name": display_name(c),
            "group": c["group"],
            "note": c.get("note", ""),
            "fields": c["fields"],
        }
        for c in CERTIFICATES
    ]
