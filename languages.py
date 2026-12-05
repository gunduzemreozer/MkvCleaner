import re
import shutil
import subprocess
from functools import cache

# ISO 639-1 and 639-2/B codes from mkvmerge --list-languages (MKVToolNix 104).
# The ISO 639-2 registration authority publishes the B/T equivalents at
# https://www.loc.gov/standards/iso639-2/php/code_list-utf8.php
_ALPHA2 = dict(pair.split(":") for pair in """
aa:aar ab:abk ae:ave af:afr ak:aka am:amh an:arg ar:ara as:asm av:ava ay:aym az:aze ba:bak
be:bel bg:bul bi:bis bm:bam bn:ben bo:tib br:bre bs:bos ca:cat ce:che ch:cha co:cos cr:cre
cs:cze cu:chu cv:chv cy:wel da:dan de:ger dv:div dz:dzo ee:ewe el:gre en:eng eo:epo es:spa
et:est eu:baq fa:per ff:ful fi:fin fj:fij fo:fao fr:fre fy:fry ga:gle gd:gla gl:glg gn:grn
gu:guj gv:glv ha:hau he:heb hi:hin ho:hmo hr:hrv ht:hat hu:hun hy:arm hz:her ia:ina id:ind
ie:ile ig:ibo ii:iii ik:ipk io:ido is:ice it:ita iu:iku ja:jpn jv:jav ka:geo kg:kon ki:kik
kj:kua kk:kaz kl:kal km:khm kn:kan ko:kor kr:kau ks:kas ku:kur kv:kom kw:cor ky:kir la:lat
lb:ltz lg:lug li:lim ln:lin lo:lao lt:lit lu:lub lv:lav mg:mlg mh:mah mi:mao mk:mac ml:mal
mn:mon mr:mar ms:may mt:mlt my:bur na:nau nb:nob nd:nde ne:nep ng:ndo nl:dut nn:nno no:nor
nr:nbl nv:nav ny:nya oc:oci oj:oji om:orm or:ori os:oss pa:pan pi:pli pl:pol ps:pus pt:por
qu:que rm:roh rn:run ro:rum ru:rus rw:kin sa:san sc:srd sd:snd se:sme sg:sag si:sin sk:slo
sl:slv sm:smo sn:sna so:som sq:alb sr:srp ss:ssw st:sot su:sun sv:swe sw:swa ta:tam te:tel
tg:tgk th:tha ti:tir tk:tuk tl:tgl tn:tsn to:ton tr:tur ts:tso tt:tat tw:twi ty:tah ug:uig
uk:ukr ur:urd uz:uzb ve:ven vi:vie vo:vol wa:wln wo:wol xh:xho yi:yid yo:yor za:zha zh:chi
zu:zul
""".split())
_ISO_639_2B = set("""
aar abk ace ach ada ady afa afh afr ain aka akk alb ale alg alt amh ang anp apa ara arc arg
arm arn arp art arw asm ast ath aus ava ave awa aym aze bad bai bak bal bam ban baq bas bat
bej bel bem ben ber bho bih bik bin bis bla bnt bos bra bre btk bua bug bul bur byn cad cai
car cat cau ceb cel cha chb che chg chi chk chm chn cho chp chr chu chv chy cmc cnr cop cor
cos cpe cpf cpp cre crh crp csb cus cze dak dan dar day del den dgr din div doi dra dsb dua
dum dut dyu dzo efi egy eka elx eng enm epo est ewe ewo fan fao fat fij fil fin fiu fon fre
frm fro frr frs fry ful fur gaa gay gba gem geo ger gez gil gla gle glg glv gmh goh gon gor
got grb grc gre grn gsw guj gwi hai hat hau haw heb her hil him hin hit hmn hmo hrv hsb hun
hup iba ibo ice ido iii ijo iku ile ilo ina inc ind ine inh ipk ira iro ita jav jbo jpn jpr
jrb kaa kab kac kal kam kan kar kas kau kaw kaz kbd kha khi khm kho kik kin kir kmb kok kom
kon kor kos kpe krc krl kro kru kua kum kur kut lad lah lam lao lat lav lez lim lin lit lol
loz ltz lua lub lug lui lun luo lus mac mad mag mah mai mak mal man mao map mar mas may mdf
mdr men mga mic min mis mkh mlg mlt mnc mni mno moh mon mos mul mun mus mwl mwr myn myv nah
nai nap nau nav nbl nde ndo nds nep new nia nic niu nno nob nog non nor nqo nso nub nwc nya
nym nyn nyo nzi oci oji ori orm osa oss ota oto paa pag pal pam pan pap pau peo per phi phn
pli pol pon por pra pro pus que raj rap rar roa roh rom rum run rup rus sad sag sah sai sal
sam san sas sat scn sco sel sem sga sgn shn sid sin sio sit sla slo slv sma sme smi smj smn
smo sms sna snd snk sog som son sot spa srd srn srp srr ssa ssw suk sun sus sux swa swe syc
syr tah tai tam tat tel tem ter tet tgk tgl tha tib tig tir tiv tkl tlh tli tmh tog ton tpi
tsi tsn tso tuk tum tup tur tut tvl twi tyv udm uga uig ukr umb und urd uzb vai ven vie vol
vot wak wal war was wel wen wln wol xal xho yao yap yid yor ypk zap zbl zen zgh zha znd zul
zun zxx zza
""".split())

_TERMINOLOGICAL = dict(pair.split(":") for pair in """
alb:sqi arm:hye baq:eus bur:mya chi:zho cze:ces dut:nld fre:fra geo:kat ger:deu
gre:ell ice:isl mac:mkd mao:mri may:msa per:fas rum:ron slo:slk tib:bod wel:cym
""".split())
_ISO_639_2 = _ISO_639_2B | set(_TERMINOLOGICAL.values())
_NON_LANGUAGES = {"und", "mul", "mis", "zxx"}


@cache
def mkvmerge_language_codes() -> frozenset[str]:
    executable = shutil.which("mkvmerge")
    if executable is None:
        return frozenset()
    try:
        result = subprocess.run(
            [executable, "--ui-language", "en_US", "--output-charset", "UTF-8", "--list-languages"],
            capture_output=True, encoding="utf-8", errors="replace", check=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    return frozenset(re.findall(r"\|\s*([a-z]{3})\s*\|", result.stdout))

_PREFERRED_TAGS = {
    "art-lojban": "jbo", "en-gb-oed": "en", "i-ami": "ami", "i-bnn": "bnn",
    "i-hak": "hak", "i-klingon": "tlh", "i-lux": "lb", "i-navajo": "nv",
    "i-pwn": "pwn", "i-tao": "tao", "i-tay": "tay", "i-tsu": "tsu",
    "no-bok": "nb", "no-nyn": "nn", "sgn-be-fr": "sfb", "sgn-be-nl": "vgt",
    "sgn-ch-de": "sgg", "zh-guoyu": "cmn", "zh-hakka": "hak",
    "zh-min-nan": "nan", "zh-xiang": "hsn",
}
_DEPRECATED_PRIMARY = {
    "bh": "bih", "iw": "he", "in": "id", "ji": "yi", "mo": "ro", "sh": "hbs",
    "mol": "ron", "scc": "srp", "scr": "hrv",
}

# Match language, extlangs, script, region, variants, extensions, and private use.
_LANGUAGE_TAG = re.compile(
    r"([a-z]{2,3})(?:-([a-z]{3})(?:-[a-z]{3}){0,2})?"
    r"(?:-[a-z]{4})?(?:-(?:[a-z]{2}|[0-9]{3}))?"
    r"(?:-(?:[a-z0-9]{5,8}|[0-9][a-z0-9]{3}))*"
    r"(?:-[0-9a-wy-z](?:-[a-z0-9]{2,8})+)*(?:-x(?:-[a-z0-9]{1,8})+)?"
)


def normalize_language(value: object) -> str | None:
    """Return a language for comparison, using ISO 639-2/T where available."""
    if not isinstance(value, str):
        return None

    tag = value.strip().lower().replace("_", "-")
    match = _LANGUAGE_TAG.fullmatch(_PREFERRED_TAGS.get(tag, tag))
    if not match:
        return None

    primary = match[2] or match[1]
    primary = _DEPRECATED_PRIMARY.get(primary, primary)
    code = _ALPHA2.get(primary, primary)
    if code in _NON_LANGUAGES or (code not in _ISO_639_2 and code not in mkvmerge_language_codes()):
        return None
    return _TERMINOLOGICAL.get(code, code)


def iso639_1(value: object) -> str | None:
    """Convert a recognized language to an OpenSubtitles/Whisper two-letter code."""
    normalized = normalize_language(value)
    if not normalized:
        return None
    return next(
        (alpha2 for alpha2, code in _ALPHA2.items()
         if _TERMINOLOGICAL.get(code, code) == normalized),
        None,
    )


def track_language(track: dict) -> str | None:
    props = track.get("properties", {})
    # An explicit but undetermined IETF tag takes precedence over the legacy field.
    return normalize_language(props.get("language_ietf") or props.get("language"))


def filename_language(token: str) -> str | None:
    code = normalize_language(token)
    return code if code in _ISO_639_2 else None
