; Match the edit form's CDF context without opening a form.
procedure(vcoCdfInvoke(inst names port)
  let((cdfgData cdfgForm ran init done)
    cdfgData = cdfGetInstCDF(inst)
    cdfgForm = nil
    when(cdfgData
      init = cdfgData~>formInitProc
      done = cdfgData~>doneProc
      when(init && init != ""
        ran = t
        unless(errset(evalstring(sprintf(nil "%s(cdfgData)" init)) t)
          fprintf(port "ERROR\tformInit\n")))
      foreach(p cdfgData~>parameters
        when(p~>callback && p~>callback != ""
          ran = t
          when(member(p~>name names)
            unless(errset(evalstring(p~>callback) t)
              fprintf(port "ERROR\tcallback %s\n" p~>name)))))
      when(done && done != ""
        ran = t
        unless(errset(evalstring(sprintf(nil "%s(inst)" done)) t)
          fprintf(port "ERROR\tdone\n"))))
    ran))

procedure(vcoCdfRead(inst port pairs passive)
  let((cdf prop field)
    cdf = cdfGetInstCDF(inst)
    foreach(pair pairs
      prop = dbFindProp(inst car(pair))
      field = cdf && get(cdf car(pair))
      fprintf(port "PARAM\t%s\t%L\t%L\n" car(pair) cadr(pair)
        if(prop then prop~>value else field && field~>value)))
    when(passive && cdf
      foreach(p cdf~>parameters
        prop = dbFindProp(inst p~>name)
        fprintf(port "FIELD\t%s\t%L\t%L\t%L\t%L\t%L\t%L\n" p~>name p~>prompt p~>units
          if(prop then prop~>value else p~>value) if(prop then t else nil) p~>defValue p~>editable)))))

; A field the edit form never lets the user change (editable "nil"): the PDK's callbacks compute it.
procedure(vcoCdfLocked(inst name)
  let((cdf field)
    cdf = cdfGetInstCDF(inst)
    field = cdf && get(cdf name)
    field && stringp(field~>editable) && field~>editable == "nil"))
