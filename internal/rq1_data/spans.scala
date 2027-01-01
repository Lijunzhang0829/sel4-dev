import isabelle.*
@main def census(args: String*) = {
 var syn = Thy_Header.bootstrap_syntax
 val root=Path.explode("$ISABELLE_HOME/src")
 val fs=java.nio.file.Files.walk(java.nio.file.Paths.get((root + Path.basic("HOL")).file.toString),1)
 val files=fs.toArray.map(_.toString).filter(_.endsWith(".thy"))
 for (f <- Array((root+Path.explode("Pure/Pure.thy")).file.toString) ++ files) {
   val txt=File.read(Path.explode(f))
   if (txt.contains("keywords")) {
    val name = new java.io.File(f).getName.stripSuffix(".thy")
    val h=Thy_Header.read(Document.Node.Name(f,name),Scan.char_reader(txt),strict=false)
    syn=syn.add_keywords(h.keywords)
   }
 }
 for (f <- args) {
   val src=File.read(Path.explode(f))
   var offset=0
   for(span <- syn.parse_spans(src)) {
     val cmd=span.content.find(_.is_command)
     val name=cmd.map(_.source).getOrElse("-")
     val tag=if(cmd.exists(t=>syn.keywords.is_command(t,Keyword.proof))) "proof" else "other"
     val raw=span.content.map(_.source).mkString
     val clean=span.content.map(t=>if(t.is_comment) " "+t.source.filter(_=='\n') else t.source).mkString
     val b64=java.util.Base64.getEncoder.encodeToString(clean.getBytes("UTF-8"))
     println(List(f,name,tag,offset,raw.length,b64).mkString("\t"))
     offset+=raw.length
   }
   require(offset==src.length)
 }
}
