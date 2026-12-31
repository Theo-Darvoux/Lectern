rule RTF_Equation_Editor_Exploit
{
    meta:
        description = "RTF document exploiting Equation Editor (CVE-2017-11882 / CVE-2018-0802)"
        severity = "high"

    strings:
        // RTF magic
        $rtf = "{\\rtf"
        // Equation Editor OLE class IDs (common exploit targets)
        $eq1 = "0002CE02" ascii nocase
        $eq2 = "0002ce02-0000-0000-c000-000000000046" ascii nocase
        // Equation.3 ProgID
        $eq3 = "Equation.3" ascii nocase
        // OLE object embedding in RTF
        $obj = "\\objdata" ascii nocase
        $objemb = "\\objclass" ascii nocase

    condition:
        $rtf at 0 and ($obj or $objemb) and any of ($eq*)
}

rule RTF_Embedded_Object_Suspicious
{
    meta:
        description = "RTF with embedded OLE object and suspicious control words"
        severity = "medium"

    strings:
        $rtf = "{\\rtf"
        $obj = "\\object" ascii
        $embed = "\\objdata" ascii
        // Package shell object — used to embed arbitrary files
        $pkg = "Package" ascii nocase
        $shell = "OLE2Link" ascii nocase

    condition:
        $rtf at 0 and $obj and $embed and ($pkg or $shell)
}

rule PDF_Name_Hex_Obfuscation
{
    meta:
        description = "PDF using hex-encoded name obfuscation to hide dangerous actions"
        severity = "high"

    strings:
        $pdf = "%PDF-"
        // Hex-obfuscated /JavaScript — e.g. /J#61vaScript, /Jav#61Script
        $js_obf1 = /\/J#[0-9a-fA-F]{2}/ ascii
        $js_obf2 = /\/Ja#[0-9a-fA-F]{2}/ ascii
        // Hex-obfuscated /OpenAction
        $oa_obf = /\/O#[0-9a-fA-F]{2}en/ ascii
        // Hex-obfuscated /Launch
        $la_obf = /\/L#[0-9a-fA-F]{2}unch/ ascii

    condition:
        $pdf at 0 and any of ($js_obf*, $oa_obf, $la_obf)
}

rule Encrypted_Document_Indicator
{
    meta:
        description = "Password-protected or encrypted document (cannot be scanned)"
        severity = "medium"

    strings:
        // OLE2 encrypted document markers
        $ole = { D0 CF 11 E0 A1 B1 1A E1 }
        $enc1 = "EncryptedPackage" ascii wide
        $enc2 = "StrongEncryptionDataSpace" ascii wide
        $enc3 = "Microsoft.Container.EncryptionTransform" ascii wide

        // ZIP with encryption bit set (general purpose bit flag, bit 0)
        // This covers encrypted OOXML documents
        $pk_enc = { 50 4B 03 04 ?? ?? 01 00 }

    condition:
        ($ole at 0 and any of ($enc*)) or
        ($pk_enc at 0)
}
