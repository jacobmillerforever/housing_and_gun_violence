"""Bidirectional parcel timelines with masked annual supervision; no launch code."""
import math
from pathlib import Path
import torch
from torch import nn
from torch.nn import functional as F


class ParcelTimeline(nn.Module):
    def __init__(self,numeric_count,categorical_count,class_count,config,encoder_weights=None):
        super().__init__()
        self.config=config
        self.numeric_count=numeric_count
        self.image_dimension=config['image_feature_dimension']
        # The encoder is prepared explicitly; importing or constructing never downloads weights.
        from torchvision.models import resnet18
        self.encoder=resnet18(weights=None)
        if encoder_weights:
            self.encoder.load_state_dict(torch.load(Path(encoder_weights),map_location='cpu',weights_only=True))
        old=self.encoder.conv1
        self.encoder.conv1=nn.Conv2d(4,old.out_channels,old.kernel_size,old.stride,old.padding,bias=False)
        with torch.no_grad():
            self.encoder.conv1.weight[:,:3].copy_(old.weight)
            self.encoder.conv1.weight[:,3:].zero_()
        self.encoder.fc=nn.Identity()
        for parameter in self.encoder.parameters():parameter.requires_grad_(False)
        self.encoder.eval()
        self.categories=nn.ModuleList([nn.Embedding(config['categorical_buckets'],config['categorical_embedding_dimension'],padding_idx=0)
            for _ in range(categorical_count)])
        width=config['model_dimension']
        incoming=2*numeric_count+categorical_count*config['categorical_embedding_dimension']+2*self.image_dimension+4
        self.fusion=nn.Sequential(nn.Linear(incoming,width),nn.GELU(),nn.LayerNorm(width))
        layer=nn.TransformerEncoderLayer(width,config['attention_heads'],4*width,config['dropout'],
            activation='gelu',batch_first=True,norm_first=True)
        self.temporal=nn.TransformerEncoder(layer,config['temporal_layers'],enable_nested_tensor=False)
        # Avoid identical initialization of the cloned encoder layers.
        for layer in self.temporal.layers:
            for parameter in layer.parameters():
                if parameter.ndim>1:nn.init.xavier_uniform_(parameter)
        self.cmap=nn.Linear(width,class_count)
        self.site=nn.Linear(width,len(config['human_site_classes']))
        self.binary=nn.Linear(width,2)

    def train(self,mode=True):
        super().train(mode);self.encoder.eval();return self

    @torch.no_grad()
    def encode_images(self,images):
        """N x 4 x H x W; the fourth channel is a stored target mask when available."""
        self.encoder.eval()
        output=[]
        for chunk in images.split(self.config['image_chunk_size']):
            e=self.encoder
            x=e.maxpool(e.relu(e.bn1(e.conv1(chunk))))
            x=e.layer4(e.layer3(e.layer2(e.layer1(x))))
            global_pool=x.mean(dim=(-2,-1))
            mask=F.interpolate(chunk[:,3:4],size=x.shape[-2:],mode='area')
            mass=mask.sum(dim=(-2,-1))
            target_pool=(x*mask).sum(dim=(-2,-1))/mass.clamp_min(1e-6)
            output.append(torch.where(mass>0,.5*(global_pool+target_pool),global_pool))
        return torch.cat(output) if output else images.new_zeros((0,self.image_dimension))

    @staticmethod
    def calendar(years,width):
        # Continuous calendar values work for both 16 and 17+ annual positions.
        offsets=(years.to(torch.float32)-2010).unsqueeze(-1)
        frequency=torch.exp(torch.arange(0,width,2,device=years.device,dtype=torch.float32)*(-math.log(10000.0)/width))
        encoded=torch.zeros((*years.shape,width),device=years.device)
        encoded[...,0::2]=torch.sin(offsets*frequency)
        encoded[...,1::2]=torch.cos(offsets*frequency)
        return encoded

    def forward(self,batch):
        numeric=batch['numeric'];missing=batch['numeric_missing']
        valid=batch['context_valid'].bool()
        if not valid.any(dim=1).all():raise ValueError('Every parcel needs at least one unpadded year')
        if not torch.isfinite(numeric).all():raise ValueError('Numeric inputs must be finite with explicit missingness')
        categories=[embedding(batch['categorical'][...,i]) for i,embedding in enumerate(self.categories)]
        available=batch['image_available'].to(numeric.dtype)
        images=batch['image_features']*available.unsqueeze(-1)
        inputs=[numeric,missing.to(numeric.dtype),images.flatten(-2),available,batch['mask_available'].to(numeric.dtype)]+categories
        encoded=self.fusion(torch.cat(inputs,dim=-1))
        encoded=encoded+self.calendar(batch['years'],encoded.shape[-1])
        encoded=self.temporal(encoded,src_key_padding_mask=~valid)
        return {'cmap':self.cmap(encoded),'site':self.site(encoded),'binary':self.binary(encoded)}


def masked_loss(outputs,batch,config,*,mask_name='fit_mask',class_weights=None):
    losses={}
    for head,weight in [('cmap',1.),('site',config['human_auxiliary_weight']),('binary',config['human_auxiliary_weight'])]:
        labels=batch[head+'_target']
        valid=batch[head+'_'+mask_name].bool() & batch['context_valid'].bool() & labels.ge(0)
        if valid.any():
            losses[head]=weight*F.cross_entropy(outputs[head][valid],labels[valid],
                weight=class_weights if head=='cmap' else None)
        else:losses[head]=outputs[head].sum()*0
    return sum(losses.values()),losses


def endpoint_batch(batch,cutoff,numeric_names,categorical_names=()):
    """Extra endpoint task; the primary full-panel batch is never truncated."""
    result={k:(v.clone() if torch.is_tensor(v) else v) for k,v in batch.items()}
    cutoff=cutoff.to(batch['years'].device).reshape(-1,1)
    result['context_valid']=batch['context_valid'] & batch['years'].le(cutoff)
    for head in ['cmap','site','binary']:
        for mask in ['fit_mask','validation_mask','observed_mask']:
            key=head+'_'+mask
            if key in batch:result[key]=batch[key] & batch['years'].eq(cutoff)
    import re
    for i,name in enumerate(numeric_names):
        match=re.search(r'_lead([0-9]+)$',name)
        if match:
            unavailable=batch['years']+int(match.group(1))>cutoff
            result['numeric'][...,i].masked_fill_(unavailable,0)
            result['numeric_missing'][...,i]|=unavailable
    for i,name in enumerate(categorical_names):
        match=re.search(r'_lead([0-9]+)$',name)
        if match:
            result['categorical'][...,i].masked_fill_(batch['years']+int(match.group(1))>cutoff,0)
    return result
